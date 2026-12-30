"""Private Harness Runtime persistence and restoration."""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Iterator, MutableSequence, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace as _dataclass_replace
from datetime import UTC, datetime
from enum import StrEnum
import errno
import hashlib
import io
from itertools import compress, count, filterfalse, repeat
import json
import logging
from operator import is_not
import os
from pathlib import Path
import random
import re
import secrets
import shutil
from stat import S_ISREG
from threading import Lock, RLock
import time
from typing import Annotated, Any, Literal, Self, assert_never, cast
import weakref
import zlib

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    WrapSerializer,
    field_validator,
    model_serializer,
    model_validator,
)
import rfc8785

from mistralai_vibe_local_harness import HarnessSession
from mistralai_vibe_local_harness.protocol import (
    RustAcceptedApplyResult,
    RustActionAbandonedObservation,
    RustActionDirective,
    RustActionsNextAction,
    RustAudioContentBlock,
    RustBackgroundProcessNotificationSource,
    RustCapabilitiesChange,
    RustContentBlock,
    RustDispatchActionDirective,
    RustEmbeddedResourceContentBlock,
    RustEvent,
    RustHarnessCapabilitySet,
    RustHarnessConfig,
    RustHarnessHookBinding,
    RustHarnessInput,
    RustHarnessSettings,
    RustHookCompletedEvent,
    RustHookFailedEvent,
    RustImageContentBlock,
    RustKeepActionDirective,
    RustLLMCallAction,
    RustModelInputUpdate,
    RustModelMessageReplace,
    RustModelToolCallPart,
    RustModelToolCatalogKeep,
    RustNotificationEvent,
    RustPendingHookCallAction,
    RustPluginContextDefinition,
    RustPluginsChange,
    RustPostAgentTurnHookAction,
    RustPostLlmCallHookAction,
    RustPostToolCallHookAction,
    RustPreAgentTurnHookAction,
    RustPromptSettings,
    RustProvidedToolDefinition,
    RustReasoningPart,
    RustReconfigureEvent,
    RustRefreshActionDirective,
    RustResourceLinkContentBlock,
    RustSessionInspection,
    RustSessionTransition,
    RustSettingsChange,
    RustSystemInstructionsChange,
    RustTextContentBlock,
    RustUserMessageEvent,
    parse_apply_result,
)
from mistralai_vibe_local_harness.session_protocol import (
    TURN_QUEUE_MAX_ITEMS,
    JsonObject,
    PublicSessionState,
    TurnQueue,
)
from mistralai_vibe_local_harness.vibe import _session_log
from mistralai_vibe_local_harness.vibe._errors import (
    HarnessCommandConflictError,
    HarnessInvalidSessionStoreError,
    HarnessReplayDivergenceError,
    HarnessSessionBusyError,
    HarnessStoreRequiresNewerReaderError,
    HarnessStoreRequiresNewerWriterError,
)
from mistralai_vibe_local_harness.vibe._history import (
    EntrySkeleton,
    HistoryEntries,
    Scope,
    StoredHistoryChunk,
    entry_index,
    entry_skeleton,
    filter_entries,
    has_stored_prefix,
    history_copy,
    history_entry_id,
    history_skeletons,
    history_window,
    materialized_history,
    prefix_facts,
    same_history,
    split_at_shared_chunks,
)
from mistralai_vibe_local_harness.vibe._paths import PRIVATE_DIRECTORY_MODE
from mistralai_vibe_local_harness.vibe._process_actions import (
    process_id as expected_process_id,
)
from mistralai_vibe_local_harness.vibe._public_content import public_content_block
from mistralai_vibe_local_harness.vibe._subagents import (
    ActiveSessionLifecycle,
    ForkSessionIdentity,
    ParentOriginatedChildCommandReceipt,
    RootSessionIdentity,
    SessionIdentity,
    SessionRuntimeLifecycle,
    SubagentRuntimeState,
    SubagentSessionIdentity,
)
from mistralai_vibe_local_harness.vibe._tool_schemas import (
    taking_objects_only,
    type_is_not_object,
)
from mistralai_vibe_local_harness.vibe.completion_profile import (
    DEFAULT_CONTEXT_WINDOW,
    DEFAULT_IMAGE_TOKENS,
    SUMMARY_HEADROOM_CAP,
    threshold_bounds,
)

STORE_FORMAT = "mistral.vibe.unified-session-store/v1"
# Readers accept minor versions up to READABLE_STORE_FORMAT_MINOR and reject higher
# ones.
# 2: projection deltas; 3: checkpoint-derived interop exports;
# 4: chunked transcripts; 5: checkpoint capability baselines;
# 6: self-describing reservations and abandoned receipts;
# 7: checkpoint configuration baselines and recorded transition shapes;
# 8: pruned request and result bodies on any settled Action but a process, and
#    pooled capability catalogs.
# 9: atomic session relocation and system-instruction baselines.
# 10: a generation's first Core input leaves out each configuration baseline the
#     generation already records.
# An additive field needs no bump: an older reader keeps what it cannot
# interpret and writes it back. Bump only for a change an older reader must not
# attempt, which is the one thing this number is allowed to mean.
# Downgrading after a newer build writes the store is unsupported, except to a
# build that already reads that minor (READABLE_STORE_FORMAT_MINOR).
STORE_FORMAT_MINOR = 10
# 11, read ahead of being written: a generation names a pooled chunk held only
# gzip-compressed, which a reader before 11 cannot find. It means that alone, so
# this build writes 11 exactly while its generation names such a chunk and 10
# once none is left; a reader-breaking change other than gzip chunks takes 12.
_GZIP_CHUNKS_MINOR = 11
# 12: the session may be an append-only log, which ``CURRENT`` says
# with ``layout: "log"``. This build reads one and never writes to it.
_LOG_LAYOUT_MINOR = 12
READABLE_STORE_FORMAT_MINOR = _LOG_LAYOUT_MINOR
# A reader before this minor replays a missing baseline under its own configuration.
_GENERATION_BASELINE_MINOR = 10
# Sealing a chunk once its contents pass this size makes a chunk's identity a
# function of the list prefix alone, so appending leaves every sealed chunk
# byte-identical and only the open tail is rewritten.
_CHUNK_TARGET_BYTES = 64 * 1024
_CHUNKS_DIRNAME = "chunks"
_DOCUMENTS_DIRNAME = "documents"
_QUARANTINE_DIRNAME = "quarantine"
logger = logging.getLogger(__name__)
_read_caller: ContextVar[str | None] = ContextVar("store_read_caller", default=None)


@contextmanager
def store_read_caller(caller: str) -> Iterator[None]:
    """Names, in the DEBUG line of each store read from disk, the work behind it.

    Tasks started inside inherit the name, so a read a long-lived task makes
    later names the request that started that task.
    """
    token = _read_caller.set(caller)
    try:
        yield
    finally:
        _read_caller.reset(token)


def _log_disk_read(
    session_id: str,
    kind: Literal["full", "lazy", "tail", "chunk"],
    size: int,
    outcome: BaseException | Literal["declined"] | None = None,
) -> None:
    """``size`` counts the documents read in full, so a failed read can report
    fewer bytes than it took from disk.
    """
    logger.debug(
        "Session store read session=%s kind=%s bytes=%d caller=%s%s",
        session_id,
        kind,
        size,
        _read_caller.get() or "unknown",
        ""
        if outcome is None
        else " declined"
        if outcome == "declined"
        else f" failed={type(outcome).__name__}",
    )


class _ReadBytes:
    __slots__ = ("count", "lazy")

    def __init__(self) -> None:
        self.count = 0
        self.lazy = False


# A chunk is named by the digest of its uncompressed canonical bytes whatever its
# codec: a pooled chunk is either plain ``<digest>.json`` or gzip-compressed
# ``<digest>.json.gz``, so reuse and collection never depend on the codec and a
# store holding both still reads.
_CHUNK_FILE_PATTERN = re.compile(r"^([0-9a-f]{64})\.json(?:\.gz)?$")
_COMPRESSED_CHUNK_SUFFIX = ".json.gz"
_SKELETON_FIELDS = 7
_SKELETON_FILE_PATTERN = re.compile(r"^([0-9a-f]{64})\.json$")
_PLAIN_CHUNK_SUFFIX = ".json"
_GZIP_WBITS = 31
# A chunk is unbounded by the document cap: it holds one item past the seal
# target, and an item can be large. This ceiling only stops a corrupt or hostile
# gzip file from inflating without limit; a plain chunk has no limit at all.
_MAX_INFLATED_CHUNK_BYTES = 1024 * 1024 * 1024
# A load re-reads most of the transcript it read last time, so without a cache
# the pool turns one document read into one read per chunk. Chunks are named by
# their digest, so a cached body can never be stale; overflowing the budget
# costs re-reads, never correctness.
_CHUNK_CACHE_BYTES = 16 * 1024 * 1024
_CHECKPOINT_MESSAGES_PATH = ("context", "messages")
_CAPABILITY_CATALOG_KEY = "core_capabilities"
_PROJECTION_HISTORY_PATH = ("snapshot", "history", "entries")
# One skeleton document per sealed history chunk, named by the chunk's digest:
# it never changes, so any generation naming that chunk can use it, whichever
# build wrote the generation. Builds that predate it neither read nor collect it.
_HISTORY_INDEX_DIRNAME = "history-index"
_HISTORY_INDEX_VERSION = 1
_GENERATION_PATTERN = re.compile(r"^[0-9]{16}$")
_MAX_GENERATION = 9_999_999_999_999_999
_RUNTIME_STATE_VERSION = 3
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_SHA256_HEX_LENGTH = 64
_JOURNAL_RECORD_DIGEST_FIELD = b',"record_sha256":"'
_SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_SWEPT_LEASE_DIRECTORIES: set[Path] = set()
_TIMESTAMP_PATTERN = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$"
)
_JOURNAL_PATH_PATTERN = re.compile(r"^journal/[0-9]{16}\.jsonl$")
_JOURNAL_SEGMENT_PATTERN = re.compile(r"^[0-9]{16}\.jsonl$")
# One past what `load` reads, because `list_sessions` and `_resolve_legacy_import_id`
# read a store they hold no lease on: retaining the predecessor gives such a reader a
# whole publication of slack before `_load_current` has to retry.
_RETAINED_GENERATIONS = 2
_MAX_DOCUMENT_BYTES = 64 * 1024 * 1024
_MAX_SAFE_JSON_INTEGER = 2**53 - 1
# ERROR_ACCESS_DENIED and ERROR_SHARING_VIOLATION, raised while another process
# holds the file open; six attempts wait about 1.5 s in total.
_WINDOWS_TRANSIENT_ERRORS = frozenset({5, 32})
_WINDOWS_REPLACE_ATTEMPTS = 6
_WINDOWS_REPLACE_BASE_DELAY_SECONDS = 0.05
# msvcrt.LK_LOCK is not a blocking OS lock: the Windows CRT repeats the same
# non-blocking LockFileEx ten times, sleeping a full second between attempts,
# then reports EDEADLOCK. Processes that lose a race therefore all sleep and
# wake together, compete again, and can exhaust their attempts while the lock
# is free most of the time. Blocking acquisition instead repeats LK_NBLCK —
# one immediate attempt at the same exclusive byte-range lock — on a short,
# jittered interval inside the same overall budget, so a waiter gets far more
# chances at a briefly free lock without waiting longer overall.
# The Vibe app server's file-lock helper keeps the same loop over the same
# on-disk protocol; change both.
_WINDOWS_LOCK_RETRY_INTERVAL_SECONDS = 0.025
_WINDOWS_LOCK_RETRY_JITTER_SECONDS = 0.025
_WINDOWS_LOCK_TIMEOUT_SECONDS = 10.0
# The errnos the Windows CRT reports for a held byte range: EACCES maps the
# ERROR_LOCK_VIOLATION a single LK_NBLCK attempt returns, and 36 (EDEADLOCK)
# is what LK_LOCK reports once its ten attempts are exhausted. Written as the
# Windows values so simulated-Windows tests see them on any host. Every caller
# opens the lock file read-write, where the CRT reports a held byte range as
# EACCES; a rarer access failure would be retried too, as LK_LOCK retried
# every failure. EBADF and EINVAL are not contention and are not retried.
_WINDOWS_LOCK_CONTENTION_ERRNOS = frozenset({errno.EACCES, 36})

type Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type Generation = Annotated[str, Field(pattern=r"^[0-9]{16}$")]
type Timestamp = Annotated[
    str,
    Field(
        pattern=(
            r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:"
            r"[0-9]{2}\.[0-9]{3}Z$"
        )
    ),
]

# Settings stored before program time limits existed lack them; they read back
# with the limits current builds configure. Settings are stored as baselines, as
# journaled settings changes, and as reserved command parameters, and every one
# of those reads goes through `_fill_program_time_limits`.
_PROGRAM_TIME_LIMIT_DEFAULTS = {"max_elapsed_ms": 60_000, "max_sleep_ms": 30_000}
# Settings stored before model facts existed held the threshold in the
# compaction policy and the image cost in a context field. They convert to
# model facts here, since the stored settings name no model to compile. The old
# threshold is kept as it was. Its window is the default one, or the smallest
# window whose largest threshold still holds it. That Core sent images, and they
# then cost a fixed 8192 tokens, the only rule left. Old context fields drop
# whether or not the settings hold model facts, since builds with facts still
# named the compaction fallback: a failed compaction now always falls back to
# the standalone request. The input modalities they named are dropped too; the
# model facts carry them now. Vibe 3.0.2 and earlier P0 builds also chose the
# image delivery here; Core now projects images from the input of the model
# that serves each request.
_OLD_CONTEXT_FIELDS = (
    "image_token_cost",
    "compaction_fallback",
    "input_modalities",
    "image_delivery",
)
# Model facts stored by earlier builds that still carried these two; they read
# back without them.
_OLD_MODEL_FACTS_FIELDS = ("max_output_tokens", "reports_cutoff")


def _fill_model_facts(value: dict[str, Any]) -> dict[str, Any]:
    context = value.get("context")
    if not isinstance(context, dict):
        return value
    if any(name in context for name in _OLD_CONTEXT_FIELDS):
        context = {n: f for n, f in context.items() if n not in _OLD_CONTEXT_FIELDS}
        value = {**value, "context": context}
    facts = context.get("model_facts")
    if isinstance(facts, dict):
        kept = {n: f for n, f in facts.items() if n not in _OLD_MODEL_FACTS_FIELDS}
        return {**value, "context": {**context, "model_facts": kept}}
    if "model_facts" in context:
        return value
    compaction = context.get("compaction")
    old_threshold = (
        compaction.get("token_threshold") if isinstance(compaction, dict) else None
    )
    default_bounds = threshold_bounds(DEFAULT_CONTEXT_WINDOW)
    if isinstance(old_threshold, int) and old_threshold > 0:
        threshold = old_threshold
    else:
        threshold = default_bounds.default
    window = (
        DEFAULT_CONTEXT_WINDOW
        if threshold <= default_bounds.maximum
        else threshold + SUMMARY_HEADROOM_CAP
    )
    filled = dict(context)
    if isinstance(compaction, dict):
        filled["compaction"] = {
            name: field
            for name, field in compaction.items()
            if name != "token_threshold"
        }
    filled["model_facts"] = {
        "context_window": window,
        "compaction_threshold": threshold,
        "compaction_threshold_max": threshold_bounds(window).maximum,
        "input_modalities": ["text", "image"],
        "image_cost": {"kind": "fixed", "tokens": DEFAULT_IMAGE_TOKENS},
    }
    return {**value, "context": filled}


def _fill_program_time_limits(value: dict[str, Any]) -> dict[str, Any]:
    tools = value.get("tools")
    programmatic = tools.get("programmatic") if isinstance(tools, dict) else None
    if not isinstance(tools, dict) or not isinstance(programmatic, dict):
        return value
    missing = {
        name: limit
        for name, limit in _PROGRAM_TIME_LIMIT_DEFAULTS.items()
        if name not in programmatic
    }
    if not missing:
        return value
    return {**value, "tools": {**tools, "programmatic": {**programmatic, **missing}}}


def _fill_stored_settings(value: object) -> object:
    if not isinstance(value, dict):
        return value
    return _fill_stock_prompts(_fill_model_facts(_fill_program_time_limits(value)))


def _fill_stock_prompts(settings: dict[str, object]) -> dict[str, object]:
    """Stored settings leave the stock guidance out; absent reads back as it."""
    if "prompts" in settings:
        return settings
    return {**settings, "prompts": _STOCK_PROMPTS}


def _fill_stored_input_settings(value: object) -> object:
    """Fill every settings change a journaled reconfigure input carries."""
    if not isinstance(value, dict):
        return value
    command = value.get("command")
    if not isinstance(command, dict) or command.get("type") != "reconfigure":
        return value
    changes = command.get("changes")
    if not isinstance(changes, list):
        return value
    filled = [
        {**change, "value": _fill_stored_settings(change.get("value"))}
        if isinstance(change, dict) and change.get("type") == "settings"
        else change
        for change in changes
    ]
    return {**value, "command": {**command, "changes": filled}}


# What a reply recorded before usage was required reads back as: the zero usage
# the adapters already report for a provider that counts nothing.
_ZERO_USAGE: dict[str, Any] = {
    "input_tokens": 0,
    "output_tokens": 0,
    "total_tokens": 0,
    "cached_input_tokens": 0,
    "cache_write_tokens": 0,
    "reasoning_tokens": 0,
}


def stored_reply(event: JsonValue) -> JsonValue:
    """A stored Action result, a reply without token usage given the zero usage."""
    if not isinstance(event, dict) or event.get("type") != "completion_succeeded":
        return event
    result = event.get("result")
    if not isinstance(result, dict) or result.get("usage") is not None:
        return event
    return {**event, "result": {**result, "usage": dict(_ZERO_USAGE)}}


def _fill_completion_usage(value: object) -> object:
    """Give a journaled reply without token usage the zero usage."""
    if not isinstance(value, dict):
        return value
    command = value.get("command")
    filled = stored_reply(cast(JsonValue, command))
    return value if filled is command else {**value, "command": filled}


def _fill_stored_input(value: object) -> object:
    return _fill_completion_usage(_fill_stored_input_settings(value))


def _drop_commits_without_call(value: object) -> object:
    """Drop committed tool results stored without their effective call.

    The call cannot be recovered once the Action's request is pruned. A stored
    transition's observations were projected when Core emitted them, and
    recovery only re-drives its next Actions, so nothing reads them again.
    """
    if not isinstance(value, dict):
        return value
    observations = value.get("observations")
    if not isinstance(observations, list):
        return value
    kept = [
        observation
        for observation in observations
        if not (
            isinstance(observation, dict)
            and observation.get("type") == "tool_result_committed"
            and "call" not in observation
        )
    ]
    if len(kept) == len(observations):
        return value
    return {**value, "observations": kept}


_STOCK_PROMPTS = RustPromptSettings(guidance="stock").model_dump(
    mode="json", by_alias=True
)


type StoredHarnessSettings = Annotated[
    RustHarnessSettings, BeforeValidator(_fill_stored_settings)
]
type StoredHarnessInput = Annotated[
    RustHarnessInput, BeforeValidator(_fill_stored_input)
]


def _dump_stored_transition(
    transition: RustSessionTransition, handler: SerializerFunctionWrapHandler
) -> object:
    """Store a transition without its model inputs or the fields that route a call's span.

    This Runtime never reads them from a restored transition, and a build whose
    Core predates them can then still load the document that holds it.
    """
    stored = _without_model_inputs(transition) or transition
    return handler(_without_tool_call_routing(stored) or stored)


type StoredSessionTransition = Annotated[
    RustSessionTransition,
    BeforeValidator(_drop_commits_without_call),
    WrapSerializer(_dump_stored_transition),
]


def parse_stored_settings(value: JsonValue) -> RustHarnessSettings:
    """Read settings that a reserved command persisted as its parameters."""
    return RustHarnessSettings.model_validate(_fill_stored_settings(value))


class _StoredModel(BaseModel):
    """Base of every persisted document shape.

    Unknown fields are kept, not rejected. One store is read and rewritten by
    whichever build a machine happens to run, and a product may ship several
    surfaces that each carry their own Runtime, so meeting a document written by
    a newer build is ordinary rather than exceptional. Allowing extras lets that
    load succeed, and pydantic carries the unknown keys back out through
    ``model_dump``, so the older build's next publication cannot silently erase
    state it never understood. That holds only for a document advanced from the
    loaded instance with ``model_copy``: one rebuilt from the fields this build
    names drops the rest. The pointer and the manifest are the exception, because
    they describe the generation being written and are rebuilt for each one.
    What protects a reader from a store it must not touch is
    ``STORE_FORMAT_MINOR``, not field-level strictness.
    """

    model_config = ConfigDict(extra="allow")


class _SettingsDocument(_StoredModel):
    """Pin exact replay instructions outside the strict Core protocol.

    Older readers preserve unknown document fields but reject unknown prompt
    settings. Key reconfigurations by change index, not by the active route:
    a journal can span multiple models and catalogue revisions.
    """

    @model_serializer(mode="wrap")
    def _store_prompts(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        instructions: dict[str, str] = {}
        for slot, settings in self._settings_slots(data):
            prompts = settings.get("prompts")
            if not isinstance(prompts, dict):
                continue
            compaction = prompts.pop("compaction", None)
            if compaction is not None:
                instructions[slot] = compaction["in_context"]
            if prompts == _STOCK_PROMPTS:
                del settings["prompts"]
        if instructions:
            data["compaction_instructions"] = instructions
        return data

    @model_validator(mode="before")
    @classmethod
    def _restore_prompts(cls, value: object) -> object:
        if not isinstance(value, dict) or "compaction_instructions" not in value:
            return value
        data = dict(value)
        instructions = TypeAdapter(dict[str, str]).validate_python(
            data.pop("compaction_instructions")
        )
        for slot, settings in cls._settings_slots(data):
            if slot in instructions:
                settings["prompts"] = {
                    **settings.get("prompts", _STOCK_PROMPTS),
                    "compaction": {"in_context": instructions[slot]},
                }
        return data

    @staticmethod
    def _settings_slots(data: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
        for slot in ("core_settings", "checkpoint_settings"):
            settings = data.get(slot)
            if isinstance(settings, dict):
                data[slot] = settings.copy()
                yield slot, data[slot]
        item = data.get("input")
        if not isinstance(item, dict):
            return
        command = item.get("command")
        if not isinstance(command, dict) or command.get("type") != "reconfigure":
            return
        changes = list(command.get("changes", []))
        data["input"] = {**item, "command": {**command, "changes": changes}}
        for index, change in enumerate(changes):
            if (
                isinstance(change, dict)
                and change.get("type") == "settings"
                and isinstance(change.get("value"), dict)
            ):
                settings = change["value"].copy()
                changes[index] = {**change, "value": settings}
                yield str(index), settings


class HarnessStoreCapacityError(RuntimeError):
    pass


class JournalRecordExceedsPageError(HarnessStoreCapacityError):
    pass


class CurrentPointerV1(_StoredModel):
    store_format: Literal["mistral.vibe.unified-session-store/v1"] = STORE_FORMAT
    # Optional so pre-delta (minor-1) pointers restore unambiguously to 1.
    store_format_minor: int = Field(default=1, ge=1)
    session_id: str
    generation: Generation
    snapshot_sequence: int = Field(ge=0)
    manifest_sha256: Sha256

    @classmethod
    def newer_minor(cls, document: JsonValue) -> int | None:
        """Return the pointer minor when it is newer than this reader understands.

        A newer writer records a higher ``store_format_minor`` and may add
        pointer fields alongside it. The minor is read from the raw document
        first so that the reason is the minor rather than whichever unknown field
        happened to appear next to it: a higher minor means the store needs a
        newer reader. A pointer at this reader's minor describes a store it can
        read, so anything recorded beside the minor is carried unread.
        """
        if not isinstance(document, dict):
            return None
        minor = document.get("store_format_minor")
        if isinstance(minor, bool) or not isinstance(minor, int):
            return None
        return minor if minor > READABLE_STORE_FORMAT_MINOR else None


class StoredFileV1(_StoredModel):
    path: str
    sha256: Sha256
    chunks: tuple[Sha256, ...] | None = None
    """Ordered pool chunks whose concatenation refills the document's transcript.

    ``path`` and ``sha256`` then describe the envelope, which holds that list
    empty. Absent on records written before the pool existed and on records
    whose document carries no transcript, both of which are stored whole.
    """

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        if value in {"", ".", ".."} or "/" in value or "\\" in value:
            raise ValueError("generation record path must be one file name")
        return value


class StoredCheckpointV1(StoredFileV1):
    checkpoint_version: Literal[1] = 1


class RecoveryJournalSegmentV1(_StoredModel):
    path: str
    first_sequence: int = Field(ge=1)

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        if _JOURNAL_PATH_PATTERN.fullmatch(value) is None:
            raise ValueError("invalid recovery journal segment path")
        return value


class GenerationManifestV1(_StoredModel):
    manifest_version: Literal[1] = 1
    session_id: str
    generation: Generation
    created_at: Timestamp
    snapshot_sequence: int = Field(ge=0)
    execution_state: Literal["quiescent", "recoverable"]
    checkpoint: StoredCheckpointV1
    runtime_state: StoredFileV1
    projection_state: StoredFileV1
    # Only a generation written before minor 3 names an export document; the reader
    # derives that document now, and leaves the record it no longer needs unread.
    interop_export: StoredFileV1 | None = None
    recovery_journal_segment: RecoveryJournalSegmentV1

    @model_validator(mode="after")
    def validate_sequence(self) -> Self:
        if self.recovery_journal_segment.first_sequence != self.snapshot_sequence + 1:
            raise ValueError("journal segment must begin after the snapshot sequence")
        if (
            self.runtime_state.chunks is not None
            and len(self.runtime_state.chunks) != 1
        ):
            # The runtime state has no transcript. Its one poolable field is the
            # capability catalog, which travels as a single item and so always
            # seals into exactly one chunk.
            raise ValueError("a pooled capability catalog must be one chunk")
        # A quiescent generation may or may not name an export, depending on which
        # build wrote it. A recoverable one never had a committed history to export.
        if self.execution_state == "recoverable" and self.interop_export is not None:
            raise ValueError("a recoverable generation cannot have an interop export")
        # Only a build that predates the pool ever named an export, so such a record
        # is always monolithic; the chunk collector relies on that to ignore it.
        if self.interop_export is not None and self.interop_export.chunks is not None:
            raise ValueError("an interop export record predates the chunk pool")
        return self


class CommandReceiptV1(_StoredModel):
    client_command_id: str
    method: str
    params_sha256: Sha256
    state: Literal["reserved", "succeeded", "failed"]
    response: JsonValue = None
    params: dict[str, JsonValue] | None = None
    """The parameters a reserved command is resumed from.

    A reservation outlives the journal record that made it: folding the journal
    into a snapshot keeps the receipt and drops the record, so a receipt that
    described its command only by digest left nothing to resume the command
    from. Settled receipts drop the parameters again, and a reserved receipt
    restored from a generation written before this field existed has none --
    that reservation is unresumable and is reported as orphaned instead.
    """
    abandon_on_restart: bool = False
    """Whether recovery settles this reservation as failed if it is still open.

    Set when nothing will ever re-send the command, because the Runtime made
    up its ID from state a restart discards. Kept reserved, it would hold the
    Session off quiescence for good. Unset, a sender that comes back -- a
    client retrying, or a parent recovering its subagent Action -- finds the
    reservation still open and resumes it.
    """

    @model_validator(mode="after")
    def validate_params_digest(self) -> Self:
        if self.params is None:
            return self
        if self.state != "reserved":
            raise ValueError("a settled command receipt carries no parameters")
        if self.params_sha256 != sha256_json(self.params):
            raise ValueError("command parameter digest does not match its content")
        return self


_RELEASABLE_ACTION_KINDS: frozenset[str] = frozenset({
    "completion",
    "tool",
    "hook",
    "process",
    "callback",
    "child",
    "filesystem",
})
"""Kinds ``_release_settled_actions`` may drop once settled and released by Core.

Naming kinds keeps the release fail-closed: a kind added to the Literal is kept
until someone audits its read-back paths and lists it here, and
``test_every_action_kind_is_classified_for_release`` fails until they do.
"""

_BODY_PRUNABLE_ACTION_KINDS: frozenset[str] = _RELEASABLE_ACTION_KINDS - {"process"}
"""Kinds whose entries may carry ``request_pruned`` or ``result_pruned``.

Generations once kept every settled entry and dropped only its bodies, never a
process Action's; such entries still load and are released at the next
publication.
"""


class ApprovalDecisionV1(_StoredModel):
    """What the local gate decided for a tool call, and who decided it."""

    decision: str
    approval_type: str
    approval_source: str


class ApprovalRecordV1(_StoredModel):
    """How the local gate let a tool call run or refused it.

    The Runtime's own fact about the call, kept with its settled Action and shown
    on the call's effect entry. It never rides the tool result: Core stores and
    measures that result as the tool's output.
    """

    note: str | None = None
    """What the gate, a policy or a hook told the user about the approval."""
    decision: ApprovalDecisionV1 | None = None
    classification: JsonObject | None = None
    """Smart Approve's, or a tool policy's, record of how it judged the call."""


class RuntimeActionV1(_StoredModel):
    action_id: str
    kind: Literal[
        "completion", "tool", "hook", "process", "callback", "child", "filesystem"
    ]
    state: Literal["pending", "running", "succeeded", "failed"]
    request_sha256: Sha256
    request: JsonValue
    lease_id: str | None = None
    recovery_mode: Literal[
        "reconnect_or_fail", "redeliver", "idempotent_retry", "reconcile", "fail"
    ]
    process_manager_instance_id: str | None = None
    process_request_sha256: Sha256 | None = None
    prepared_process_start: PreparedProcessStartV1 | None = None
    result: JsonValue = None
    approval: ApprovalRecordV1 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    """How the local gate approved the tool call, recorded with its result.

    Left out when absent, so an Action without one keeps the stored shape it had.
    """
    request_pruned: bool = False
    """Whether a settled Action's ``request`` was dropped while its entry was kept.

    ``request_sha256`` still describes the original request. Such entries come
    from generations that dropped bodies rather than whole settled entries; this
    build releases them at its next publication unless recovery still needs them.
    """
    result_pruned: bool = False
    """Whether a settled Action's ``result`` was dropped.

    Only ``_resolve_action``'s redelivery short-circuit reads a result back, and
    only for Actions Core still holds, which were never pruned. The flag separates
    "pruned" from "never produced one" so that an unexpected read fails with an
    explanation instead of validating ``None``.
    """

    @model_validator(mode="after")
    def validate_request_digest(self) -> Self:
        if self.request_pruned:
            if self.request is not None:
                raise ValueError("a pruned action request must be empty")
            if self.kind not in _BODY_PRUNABLE_ACTION_KINDS:
                raise ValueError(f"a {self.kind} action request cannot be pruned")
            if self.state in {"pending", "running"}:
                raise ValueError("an unsettled action request cannot be pruned")
        elif self.request_sha256 != sha256_json(self.request):
            raise ValueError("action request digest does not match its content")
        if self.result_pruned:
            if self.result is not None:
                raise ValueError("a pruned action result must be empty")
            if self.kind not in _BODY_PRUNABLE_ACTION_KINDS:
                raise ValueError(f"a {self.kind} action result cannot be pruned")
            if self.state in {"pending", "running"}:
                raise ValueError("an unsettled action result cannot be pruned")
        dispatch_values = (
            self.process_manager_instance_id,
            self.process_request_sha256,
        )
        if any(value is None for value in dispatch_values) != all(
            value is None for value in dispatch_values
        ):
            raise ValueError("process dispatch identity must be complete")
        if self.prepared_process_start is not None:
            prepared = self.prepared_process_start
            if (
                self.process_manager_instance_id is None
                or prepared.start_action_id != self.action_id
                or prepared.start_call_id != _action_call_id(self.request)
                or prepared.manager_instance_id != self.process_manager_instance_id
                or _action_name(self.request) != "process.start"
            ):
                raise ValueError("prepared process start disagrees with its Action")
        return self


class RuntimeCallbackV1(_StoredModel):
    callback_id: str
    kind: str
    state: Literal["pending", "resolved", "failed"]
    routing: dict[str, JsonValue]
    result: JsonValue = None


class ProviderOperationV1(_StoredModel):
    operation_id: str
    provider: str
    state: Literal["pending", "running", "succeeded", "failed"]
    request_sha256: Sha256
    recovery_mode: Literal["reconnect_or_fail", "idempotent_retry", "fail"]
    idempotency_key: str | None = None
    result: JsonValue = None
    """Always empty on generations written since results stopped being duplicated here.

    It held a verbatim copy of the owning Action's result and nothing ever read it.
    The field survives because ``_StoredModel`` forbids extras, so older generations
    must still validate; ``_discard_provider_operation_results`` empties those as
    soon as the session next publishes.
    """


class PreparedProcessStartV1(_StoredModel):
    process_id: str
    start_action_id: str
    start_call_id: str
    manager_instance_id: str
    command: str
    cwd: str
    command_environment: Literal["unix", "git_bash", "powershell"]
    created_at: Timestamp
    description: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ManagedProcessV1(_StoredModel):
    process_id: str
    start_action_id: str
    start_call_id: str
    manager_instance_id: str
    command: str
    cwd: str
    command_environment: Literal["unix", "git_bash", "powershell"]
    pty_backend: Literal["posix", "ConPTY", "WinPTY"] | None
    start_outcome: Literal["accepted", "failed"]
    start_failure_stage: Literal["post_spawn", "persistence", "recovery"] | None
    status: Literal["running", "completed", "failed", "stopped", "orphaned"]
    # Older readers understand loss of ownership, but not the reason for it.
    released: bool = Field(default=False, exclude_if=lambda value: not value)
    exit_code: int | None = None
    created_at: Timestamp
    started_at: Timestamp | None
    finished_at: Timestamp | None
    description: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_lifecycle(self) -> Self:  # noqa: PLR0912 - one branch per lifecycle invariant
        if self.start_outcome == "accepted":
            if (
                self.start_failure_stage is not None
                or self.pty_backend is None
                or self.started_at is None
            ):
                raise ValueError("accepted process start has incomplete launch facts")
        elif self.start_failure_stage in {"post_spawn", "persistence"}:
            if (
                self.pty_backend is None
                or self.started_at is None
                or self.status not in {"completed", "failed", "orphaned"}
            ):
                raise ValueError("failed spawned process has invalid launch facts")
        elif self.start_failure_stage == "recovery":
            if (
                self.pty_backend is not None
                or self.started_at is not None
                or self.status != "orphaned"
            ):
                raise ValueError("recovered uncertain start must be orphaned")
        else:
            raise ValueError("failed process start requires a failure stage")

        if self.pty_backend == "posix" and self.command_environment != "unix":
            raise ValueError("POSIX PTY requires a Unix command environment")
        if (
            self.pty_backend in {"ConPTY", "WinPTY"}
            and self.command_environment == "unix"
        ):
            raise ValueError("Windows PTY requires a Windows command environment")
        if self.status == "running":
            if self.finished_at is not None or self.exit_code is not None:
                raise ValueError("running process cannot have terminal facts")
        elif self.finished_at is None:
            raise ValueError("terminal process requires a finish timestamp")
        elif self.status == "completed":
            if self.exit_code is None or not -(2**63) <= self.exit_code <= 2**63 - 1:
                raise ValueError("completed process requires a signed 64-bit exit code")
        elif self.exit_code is not None:
            raise ValueError("non-completed process cannot have an exit code")

        if self.started_at is not None and self.created_at > self.started_at:
            raise ValueError("process start time precedes creation")
        minimum_finished_at = self.started_at or self.created_at
        if self.finished_at is not None and minimum_finished_at > self.finished_at:
            raise ValueError("process finish time precedes its launch")
        return self


class SubmittedProcessNotificationV1(_StoredModel):
    process_id: str
    notification_id: str


class PluginLockEntryV1(_StoredModel):
    name: str
    """The provider's key, opaque here."""

    content_digest: Sha256
    """The package store's CAS key, and the only thing the SDK can act on."""


class PluginLockV1(_StoredModel):
    lock_version: Literal[1] = 1

    snapshot_digest: Sha256 | None = None
    """Absent when the session pinned no plugins, so there is nothing to name."""

    plugins: list[PluginLockEntryV1]

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        _require_sorted_unique(self.plugins, lambda item: item.name, "plugin name")
        return self


class ChildDependencyV1(_StoredModel):
    session_id: str
    stateful: bool
    state: Literal["pending", "running", "completed", "failed"]


class SessionPin(StrEnum):
    """A choice pinned to a session and restored when it reopens.

    Each member's value is the ``SessionMetadataV1`` field that stores it, so the
    storage, lookup, and propagation of pins stay generic: adding a new pin is a
    new member here plus its field below. The value stays flat in metadata, so
    older snapshots load unchanged. Members are declared in the order a restore
    applies them: a later pin can depend on what an earlier one selected.
    """

    ACTIVE_MODEL = "active_model"
    AGENT_NAME = "agent_name"
    APPROVAL_POLICY = "approval_policy"
    REASONING_EFFORT = "reasoning_effort"
    COMPLETION_CATALOGUE = "completion_catalogue"
    REFUSED_IMAGE_LIMIT = "refused_image_limit"


class ExternalImportMetadataV1(_StoredModel):
    """Source identity for a session imported from another coding harness."""

    harness: str
    session_id: str
    source_cwd: str | None = None


class SessionMetadataV1(_StoredModel):
    cwd: str | None
    # The first cwd remains a discovery key after relocation. Older generations
    # have no field, so the first move promotes their current cwd into it.
    origin_cwd: str | None = None
    # The concrete model alias pinned to the session; see ``SessionPin``.
    active_model: str | None = None
    # The agent the session runs. Before agents and approval policies split it
    # held the policy too, so a session with no ``approval_policy`` reads a
    # policy name here as its policy, and one on the default agent still writes
    # its policy here for builds that predate the split.
    agent_name: str | None = None
    approval_policy: str | None = None
    reasoning_effort: str | None = None
    # What the provider's catalogue said about the active model, as JSON, so a
    # reopen reuses it instead of asking again.
    completion_catalogue: str | None = None
    # The image limit the active model's route named when it refused a request
    # for holding more images, as JSON, so a reopen keeps the lower limit. Left
    # out while unset.
    refused_image_limit: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    root_session_id: str
    parent_session_id: str | None = None
    # The separate root session that started this one with a task; not a
    # subagent or fork parent.
    started_by_session_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    subagent_spawn_key: str | None = None
    subagent_template_digest: str | None = None
    subagent_policy_ceiling_digest: str | None = None
    external_import: ExternalImportMetadataV1 | None = None
    # Per-session hook bindings, re-supplied to the Core on every restore so the journal
    # replay matches the transitions the bindings originally produced. Handlers are
    # Runtime code and are attached from the Host registry by binding ID, not stored here.
    hook_bindings: list[RustHarnessHookBinding] = Field(default_factory=list)

    def pin(self, pin: SessionPin) -> str | None:
        return getattr(self, pin.value)

    def pin_values(self) -> dict[str, str | None]:
        """The stored pins as constructor kwargs, so propagation copies them as a set."""
        return {pin.value: getattr(self, pin.value) for pin in SessionPin}

    def relocated_to(self, cwd: str) -> SessionMetadataV1:
        """Return metadata for a move while retaining the first known cwd."""
        return self.model_copy(
            update={"cwd": cwd, "origin_cwd": self.origin_cwd or self.cwd}
        )


class _RuntimeStateBase(_SettingsDocument):
    session_id: str
    snapshot_sequence: int = Field(ge=0)
    command_receipts: list[CommandReceiptV1]
    actions: list[RuntimeActionV1]
    callbacks: list[RuntimeCallbackV1]
    provider_operations: list[ProviderOperationV1]
    processes: list[ManagedProcessV1]
    submitted_process_notifications: list[SubmittedProcessNotificationV1]
    plugin_lock: PluginLockV1
    children: list[ChildDependencyV1]
    import_provenance: ImportProvenanceV1 | None = None

    @model_validator(mode="after")
    def validate_stable_order(self) -> Self:
        _require_sorted_unique(
            self.command_receipts,
            lambda item: item.client_command_id,
            "client command ID",
        )
        _require_sorted_unique(self.actions, lambda item: item.action_id, "action ID")
        _require_sorted_unique(
            self.callbacks, lambda item: item.callback_id, "callback ID"
        )
        _require_sorted_unique(
            self.provider_operations,
            lambda item: item.operation_id,
            "provider operation ID",
        )
        _require_sorted_unique(
            self.processes, lambda item: item.process_id, "process ID"
        )
        _require_unique(
            self.processes, lambda item: item.start_action_id, "process start Action ID"
        )
        _require_sorted_unique(
            self.submitted_process_notifications,
            lambda item: item.process_id,
            "submitted process notification",
        )
        _validate_process_relationships(self.session_id, self.actions, self.processes)
        processes = {item.process_id: item for item in self.processes}
        for submitted in self.submitted_process_notifications:
            process = processes.get(submitted.process_id)
            if process is None or process.status == "running":
                raise ValueError("process notification must name a terminal process")
            if submitted.notification_id != _process_notification_id(
                process.process_id
            ):
                raise ValueError("process notification has an invalid identity")
        _require_sorted_unique(
            self.children, lambda item: item.session_id, "child session ID"
        )
        return self

    @property
    def quiescent(self) -> bool:
        return next(self._iter_unsettled_work(), None) is None

    def unsettled_work(
        self, *, besides_running_processes: bool = False
    ) -> tuple[str, ...]:
        """Describe, for a user, each piece of work that keeps the session from
        being quiescent; the session is quiescent when there is none.

        ``besides_running_processes`` leaves out the background processes that
        still run, which a caller can stop.
        """
        return tuple(
            dict.fromkeys(
                self._iter_unsettled_work(
                    running_processes=not besides_running_processes
                )
            )
        )

    def _iter_unsettled_work(self, *, running_processes: bool = True) -> Iterator[str]:
        # Lazy, so `quiescent` stops at the first piece of work it finds.
        for receipt in self.command_receipts:
            if receipt.state == "reserved":
                yield _describe_reserved_command(receipt.method)
        for action in self.actions:
            if action.state in {"pending", "running"}:
                yield _describe_unsettled_action(action)
        for callback in self.callbacks:
            if callback.state == "pending":
                yield _describe_pending_callback(callback.kind)
        for operation in self.provider_operations:
            if operation.state in {"pending", "running"}:
                yield "a model call is still running"
        for process in self.processes:
            if running_processes and process.status == "running":
                yield (
                    f"the background process {_quoted_command(process.command)} "
                    "is still running"
                )
        submitted = {item.process_id for item in self.submitted_process_notifications}
        for process in self.processes:
            if process.status != "running" and process.process_id not in submitted:
                yield (
                    f"the background process {_quoted_command(process.command)} "
                    "has ended, but the agent has not been told yet"
                )
        running_children = [
            child
            for child in self.children
            if child.stateful and child.state in {"pending", "running"}
        ]
        if not running_children:
            return
        actions = {action.action_id: action for action in self.actions}
        for child in running_children:
            yield _describe_running_child(actions.get(child.session_id))


class IdleStartsV1(_StoredModel):
    """Whether a Session started its latest Turn on its own, and whether the
    user's stop holds the Turns it would start on its own next.
    """

    # A stop that names the Turn before such a Turn raced its start, and holds
    # the Turns after it.
    last_turn_automatic: bool = False
    # Only under the experimental ``ExperimentalIdleStarts.hold_after_stop``.
    held_by_interrupt: bool = False


class ChildStopV1(_StoredModel):
    """A stop this Session sent the running Turn ``generation`` of its child
    ``agent_name``, named by its operation key ``stop_id``.

    The child's interrupted result for that Turn is the stop's own output, so it
    starts no Turn of this Session, whatever its idle-start flags say.
    """

    agent_name: str = Field(min_length=1)
    generation: int = Field(ge=1, le=_MAX_SAFE_JSON_INTEGER)
    stop_id: str = Field(min_length=1)


class RuntimeStateV3(_RuntimeStateBase):
    runtime_state_version: Literal[3] = 3
    storage_lifetime: Literal["persistent", "ephemeral"] = "persistent"
    session_metadata: SessionMetadataV1
    identity: SessionIdentity
    lifecycle: SessionRuntimeLifecycle = Field(default_factory=ActiveSessionLifecycle)
    # The Core checkpoint deliberately omits delivery state, so the Runtime owns the
    # accepted-input cursor and hands it back on restore. Older generations predate the
    # field and load as zero, which is the fresh sequence they were written against.
    core_last_input_id: int = Field(default=0, ge=0, le=_MAX_SAFE_JSON_INTEGER)
    core_task_id: str | None = Field(default=None, min_length=1)
    """The task ID of the session's current Core. ``None`` means the session ID.

    A context replacement moves Core to a fresh task ID, and every restore must
    rebuild Core under it, or its Action IDs could repeat the kept entries'.
    """
    core_capabilities: RustHarnessCapabilitySet | None = None
    """The capability set Core held when this generation's checkpoint was taken.

    A journalled input carries the same baseline beside it, but a fold leaves no
    input to carry it, and the checkpoint does not describe itself: a restore
    would then have to assume Core is on whatever set the caller supplied, which
    is how a session comes back on capabilities Core never had. Generations
    written before this field have none and keep the older assumption.
    """
    core_settings: StoredHarnessSettings | None = None
    """The settings Core held when this generation's checkpoint was taken.

    Recorded for the reason the capability set is: Core consults its settings to
    decide a transition, so a replay under the restoring process's settings can
    reach a different decision than the one the journal recorded.
    """
    core_plugins: list[RustPluginContextDefinition] | None = None
    """The plugin contexts Core held when this generation's checkpoint was taken."""
    core_system_instructions: str | None = None
    """The system instructions Core held when this generation was checkpointed."""

    pending_transition: StoredSessionTransition | None = None
    subagents: SubagentRuntimeState | None = None
    parent_command_receipts: dict[str, ParentOriginatedChildCommandReceipt] = Field(
        default_factory=dict
    )
    idle_starts: IdleStartsV1 = Field(
        default_factory=IdleStartsV1, exclude_if=lambda value: value == IdleStartsV1()
    )
    """Written with each generation; omitted while nothing is held and the latest
    Turn is no Turn the Session started on its own, so a Session without such
    Turns keeps the shape earlier releases wrote."""
    child_stops: list[ChildStopV1] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    """The stops this Session sent its children's running Turns, until the
    child's result for each Turn is delivered. Omitted when empty."""

    @model_validator(mode="after")
    def validate_identity_and_ownership(self) -> Self:
        if self.identity.session_id != self.session_id:
            raise ValueError("Runtime identity belongs to another session")
        metadata = self.session_metadata
        if (
            metadata.root_session_id != self.identity.root_session_id
            or metadata.parent_session_id != self.identity.parent_session_id
        ):
            raise ValueError("Runtime identity and session metadata disagree")
        if isinstance(self.identity, SubagentSessionIdentity):
            if not all((
                metadata.subagent_spawn_key,
                metadata.subagent_template_digest,
                metadata.subagent_policy_ceiling_digest,
            )):
                raise ValueError(
                    "a subagent requires its durable Host binding identity"
                )
            if self.subagents is not None:
                raise ValueError("a depth-one subagent cannot own subagents")
            if not isinstance(self.lifecycle, ActiveSessionLifecycle):
                raise ValueError("a subagent cannot own root tree-deletion state")
        elif self.parent_command_receipts:
            raise ValueError("a root or fork cannot retain parent command receipts")
        elif any((
            metadata.subagent_spawn_key,
            metadata.subagent_template_digest,
            metadata.subagent_policy_ceiling_digest,
        )):
            raise ValueError("a root or fork cannot carry a subagent Host binding")
        if list(self.parent_command_receipts) != sorted(self.parent_command_receipts):
            raise ValueError(
                "parent command receipts must be stored in lexical key order"
            )
        if any(
            operation_key != receipt.operation_key
            for operation_key, receipt in self.parent_command_receipts.items()
        ):
            raise ValueError("parent command receipt key must match operation_key")
        if isinstance(self.identity, SubagentSessionIdentity):
            for receipt in self.parent_command_receipts.values():
                receipt.validate_child_ownership(self.identity)
        return self

    def _iter_unsettled_work(self, *, running_processes: bool = True) -> Iterator[str]:
        if self.pending_transition is not None:
            yield "the agent's last step is still being saved"
        yield from super()._iter_unsettled_work(running_processes=running_processes)


def _load_stored_public_state(value: object) -> object:
    if isinstance(value, PublicSessionState):
        return value
    if isinstance(value, dict) and "turnQueue" not in value:
        # Stores persisted before the turn queue existed have no field to read.
        value = {
            **value,
            "turnQueue": TurnQueue(
                items=[], paused=False, max_items=TURN_QUEUE_MAX_ITEMS
            ),
        }
    if isinstance(value, dict) and "retrying" in value:
        # A provider retry is live state and means nothing after a reload: the
        # running Session sets it on its live state. Dropping it also lets a
        # retry saved in an older shape load.
        value = {key: item for key, item in value.items() if key != "retrying"}
    if isinstance(value, dict):
        value = _with_public_imported_blocks(value)
    return PublicSessionState.model_validate(value, extra="allow")


def _with_public_imported_blocks(state: dict[str, Any]) -> dict[str, Any]:
    """Repair the image and link blocks imports and forks stored as Core blocks.

    Imports and forks once stored those message blocks in the Core's shape,
    which public history readers reject: the session could be neither read
    nor deleted. Every other block is kept as stored.
    """
    history = state.get("history")
    if not isinstance(history, dict):
        return state
    entries = cast(dict[str, Any], history).get("entries")
    if not isinstance(entries, list):
        return state
    repaired = [
        {**entry, "content": [_public_imported_block(block) for block in content]}
        if isinstance(entry, dict)
        and entry.get("type") == "message"
        and isinstance(content := entry.get("content"), list)
        else entry
        for entry in entries
    ]
    return {**state, "history": {**history, "entries": repaired}}


_CORE_CONTENT_BLOCK: TypeAdapter[RustContentBlock] = TypeAdapter(RustContentBlock)


def _public_imported_block(block: object) -> object:
    if not isinstance(block, dict):
        return block
    stored_as_core = block.get("type") == "resource_link" or (
        block.get("type") == "image" and "attachment" not in block
    )
    if not stored_as_core:
        return block
    return public_content_block(_CORE_CONTENT_BLOCK.validate_python(block))


def _dump_stored_public_state(
    state: PublicSessionState, handler: SerializerFunctionWrapHandler
) -> object:
    return _with_unknown_fields(state, handler(state))


def _with_unknown_fields(value: object, dumped: JsonValue) -> JsonValue:
    """Merge the unknown fields every nested model loaded with back into ``dumped``.

    The Session Protocol models reject unknown fields, so their serializer never
    emits the ones a lenient load kept; this walk restores them at every depth.
    """
    if isinstance(value, BaseModel) and isinstance(dumped, dict):
        merged: dict[str, JsonValue] = dict(dumped)
        for name, field in type(value).model_fields.items():
            for key in (field.serialization_alias, name):
                if key is not None and key in merged:
                    merged[key] = _with_unknown_fields(
                        getattr(value, name), merged[key]
                    )
                    break
        return {**(value.model_extra or {}), **merged}
    if (
        isinstance(value, list | tuple)
        and isinstance(dumped, list)
        and len(value) == len(dumped)
    ):
        return [
            _with_unknown_fields(item, item_dumped)
            for item, item_dumped in zip(value, dumped, strict=True)
        ]
    return dumped


# The Session Protocol snapshot as the store persists it. Hosts receive the
# snapshot through the strict ``PublicSessionState``; the store reads it
# leniently and writes back the fields a newer build added at any depth, so an
# additive Session Protocol field never makes an older reader refuse a session.
StoredPublicSessionState = Annotated[
    PublicSessionState,
    BeforeValidator(_load_stored_public_state),
    WrapSerializer(_dump_stored_public_state),
]


class SparseHistoryPositionsV1(_StoredModel):
    """Session API history positions saved without those history order gives.

    Walking the saved history in order, an entry absent from ``positions``
    takes the position right after the entry before it, and the first entry
    takes 0. ``positions`` keeps the others, and those of entries the saved
    history does not hold. ``next_index`` is the position of the next new
    entry.
    """

    positions: dict[str, int] = Field(default_factory=dict)
    next_index: int = Field(default=0, ge=0)
    history_sha256: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    """Digest of the saved history's entries, in order, when positions follow it.

    A build that rewrites the history without knowing this form leaves it
    stale; the positions are then dropped rather than read against another
    history.
    """


class SessionApiFactsV1(_StoredModel):
    """Session API facts the public snapshot cannot rebuild.

    ``history_positions`` fixes each entry's Session API index; a tool entry
    holds one for its call and one for its result. ``turn_outcomes`` keeps how
    each Turn ended after the snapshot's latest Turn moves on. A journal record
    carries only the facts its advance added; folding merges them.

    A document saves these facts in a smaller form (``_saved_session_api``),
    and the models that load one convert it back (``_loaded_session_api``), so
    every instance holds every fact.
    """

    metadata_version: Literal[1] = 1
    next_history_index: int = Field(default=0, ge=0)
    history_positions: dict[str, int] = Field(default_factory=dict)
    turn_outcomes: dict[str, JsonObject] = Field(default_factory=dict)
    message_receipts: dict[str, JsonObject] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    """Accepted ``message/send`` results by idempotency key."""
    agent_config: JsonObject | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    """The Session configuration last written through the Session API."""
    tool_calls: dict[str, JsonObject] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    """Original tool call ID and arguments by public tool entry ID."""

    def merged(self, added: SessionApiFactsV1) -> SessionApiFactsV1:
        return self.model_copy(
            update={
                "next_history_index": max(
                    self.next_history_index, added.next_history_index
                ),
                "history_positions": {
                    **self.history_positions,
                    **added.history_positions,
                },
                "turn_outcomes": {**self.turn_outcomes, **added.turn_outcomes},
                "message_receipts": {**self.message_receipts, **added.message_receipts},
                "agent_config": (
                    added.agent_config
                    if added.agent_config is not None
                    else self.agent_config
                ),
                "tool_calls": {**self.tool_calls, **added.tool_calls},
            }
        )


def _fold_session_api_facts(
    current: SessionApiFactsV1 | None, added: SessionApiFactsV1 | None
) -> SessionApiFactsV1 | None:
    if added is None:
        return current
    if current is None:
        return added
    return current.merged(added)


_SPARSE_HISTORY_KEY = "sparse_history"
# The validation context key of the set a load collects, across the projection
# state and every journal record, the error types of the sparse positions it
# drops, so that it warns once.
_UNREADABLE_SPARSE_HISTORY_KEY = "unreadable_sparse_history"
"""The saved form of ``history_positions`` and ``next_history_index``.

Saved documents hold positions there and leave the two fields empty, unless an
entry of the saved history has no position. A build that does not know the key
then numbers the whole history again in order, rather than numbering entries
it has no position for after the ones it has.
"""


def _saved_session_api(
    facts: SessionApiFactsV1, snapshot: PublicSessionState | None
) -> JsonObject:
    """``facts`` as a document saves them, beside ``snapshot``.

    Leaves out the Turn outcomes a load gives back from the saved history
    (``_restored_turn_outcomes``) and moves the positions to the sparse form
    (``_sparse_positions``). A journal record has no snapshot beside it and
    keeps every outcome and every position.
    """
    document = cast(JsonObject, facts.model_dump(mode="json", by_alias=True))
    document.pop(_SPARSE_HISTORY_KEY, None)
    entries = snapshot.history.entries if snapshot is not None else None
    if snapshot is not None:
        restored = _restored_turn_outcomes(snapshot)
        document["turn_outcomes"] = {
            turn_id: outcome
            for turn_id, outcome in facts.turn_outcomes.items()
            if restored.get(turn_id) != outcome
        }
    sparse = _sparse_positions(facts, entries)
    if sparse is not None and (sparse.positions or sparse.next_index):
        document |= {
            "history_positions": {},
            "next_history_index": 0,
            _SPARSE_HISTORY_KEY: cast(
                JsonValue, sparse.model_dump(mode="json", by_alias=True)
            ),
        }
    return document


def _loaded_session_api(
    value: object, snapshot: PublicSessionState | None, unreadable: set[str]
) -> object:
    """The facts a document saved beside ``snapshot``, every one of them.

    Undoes ``_saved_session_api``. When the history is no longer the one the
    positions were saved against, because a build that does not know the
    sparse form rewrote it, the positions are dropped: the Session API view
    numbers the history again in order, as that build does. Positions saved in
    a shape this build cannot read are dropped too, and their error types
    added to ``unreadable``. Anything but a saved document passes through to
    validation.
    """
    if not isinstance(value, dict):
        return value
    document = dict(cast(JsonObject, value))
    saved_sparse = document.pop(_SPARSE_HISTORY_KEY, None)
    facts = SessionApiFactsV1.model_validate(document)
    entries = snapshot.history.entries if snapshot is not None else None
    if saved_sparse is not None and not facts.history_positions:
        # Otherwise a build that does not know the sparse form numbered the
        # history again and saved every position it gave: those are shown.
        sparse = _readable_sparse_positions(saved_sparse, unreadable)
        positions = _dense_positions(sparse, entries) if sparse is not None else None
        if sparse is not None and positions is not None:
            facts = facts.model_copy(
                update={
                    "history_positions": positions,
                    "next_history_index": max([
                        sparse.next_index,
                        *(position + 1 for position in positions.values()),
                    ]),
                }
            )
    if snapshot is not None:
        facts = facts.model_copy(
            update={
                "turn_outcomes": {
                    **_restored_turn_outcomes(snapshot),
                    **facts.turn_outcomes,
                }
            }
        )
    return facts


def _readable_sparse_positions(
    saved: JsonValue, unreadable: set[str]
) -> SparseHistoryPositionsV1 | None:
    """``saved`` as sparse positions, or None if a later build gave it a shape this one cannot read.

    The error types of a shape it cannot read are added to ``unreadable``.
    """
    try:
        return SparseHistoryPositionsV1.model_validate(saved)
    except ValidationError as error:
        # Only the error types: the saved values name history entries.
        unreadable.update(detail["type"] for detail in error.errors())
        return None


def _warn_unreadable_sparse_positions(session_id: str, unreadable: set[str]) -> None:
    """Warn once that a load of ``session_id`` dropped positions it could not read."""
    if not unreadable:
        return
    error_types = sorted(unreadable)
    logger.warning(
        "Saved Session API history positions of session %s are unreadable "
        "(%s); dropping them",
        session_id,
        ", ".join(error_types),
        extra={"session_id": session_id, "error_types": error_types},
    )


def _unreadable_sparse_history(info: ValidationInfo) -> set[str]:
    """The set the running load collects dropped positions' error types in.

    A validation without one (a record or document this build has just
    written, which it can always read) gets a set nobody reads.
    """
    context = info.context if isinstance(info.context, dict) else {}
    unreadable = context.get(_UNREADABLE_SPARSE_HISTORY_KEY)
    return unreadable if isinstance(unreadable, set) else set()


def _sparse_positions(
    facts: SessionApiFactsV1, entries: Sequence[JsonObject] | None
) -> SparseHistoryPositionsV1 | None:
    """The positions of ``facts`` without those history order gives.

    Keeps the positions of entries ``entries`` does not hold: one may still
    come back, such as streamed output the saved history leaves out. None when
    an entry of ``entries`` has no position: history order would give it one
    the Session API never showed.
    """
    from mistralai_vibe_local_harness.vibe._session_api_entries import (
        skeleton_position_ids,
    )

    positions = facts.history_positions
    kept: dict[str, int] = {}
    walked: list[str] = []
    expected = 0
    for entry_id, entry_type, *_rest in history_skeletons(entries or ()):
        for api_id in skeleton_position_ids(entry_id, entry_type):
            position = positions.get(api_id)
            if position is None:
                return None
            if position != expected:
                kept[api_id] = position
            expected = position + 1
            walked.append(api_id)
    seen = set(walked)
    kept |= {
        api_id: position for api_id, position in positions.items() if api_id not in seen
    }
    return SparseHistoryPositionsV1(
        positions=kept,
        next_index=facts.next_history_index,
        history_sha256=_walk_sha256(walked) if entries is not None else None,
    )


def _dense_positions(
    sparse: SparseHistoryPositionsV1, entries: Sequence[JsonObject] | None
) -> dict[str, int] | None:
    """Every position ``sparse`` saved beside ``entries``, or None if they are stale."""
    from mistralai_vibe_local_harness.vibe._session_api_entries import (
        skeleton_position_ids,
    )

    positions = dict(sparse.positions)
    walked: list[str] = []
    expected = 0
    for entry_id, entry_type, *_rest in history_skeletons(entries or ()):
        for api_id in skeleton_position_ids(entry_id, entry_type):
            position = sparse.positions.get(api_id, expected)
            positions.setdefault(api_id, position)
            expected = position + 1
            walked.append(api_id)
    if sparse.history_sha256 is not None and (
        _walk_sha256(walked) != sparse.history_sha256
    ):
        return None
    return positions


def _restored_turn_outcomes(snapshot: PublicSessionState) -> dict[str, JsonObject]:
    """The outcome a load gives each Turn of the saved history that has none saved.

    A Turn simply completed, from its first entry's creation to its last
    entry's update, which is also how a build that does not restore outcomes
    reads a Turn without one. A save leaves out an outcome only when it equals
    this one, and a load gives it back from the same history, so the outcome
    stays fixed even if a later rewind removes some of the Turn's entries. The
    snapshot's latest Turn is not restored: its outcome is always saved, and
    while it runs it has none.
    """
    # The Session API modules load on first use, as in ``fact_recorder``: only a
    # Session that saved facts gets here.
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        CompletedTermination,
    )
    from mistralai_vibe_local_harness.vibe._session_api_entries import (
        skeleton_position_ids,
    )

    latest = snapshot.latest_turn
    latest_id = latest.id if latest is not None else None
    times: dict[str, tuple[int, int]] = {}
    for (
        entry_id,
        entry_type,
        _kind,
        turn_id,
        created,
        updated,
        _status,
    ) in history_skeletons(snapshot.history.entries):
        if (
            turn_id is None
            or turn_id == latest_id
            or not skeleton_position_ids(entry_id, entry_type)
        ):
            continue
        first, last = times.get(turn_id, (created, updated))
        times[turn_id] = (min(first, created), max(last, updated))
    completed = cast(
        JsonValue, CompletedTermination().model_dump(mode="json", by_alias=True)
    )
    return {
        turn_id: {"startedAt": first, "completedAt": last, "termination": completed}
        for turn_id, (first, last) in times.items()
    }


def _walk_sha256(api_ids: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(api_ids).encode()).hexdigest()


def _load_journal_session_api(value: object, info: ValidationInfo) -> object:
    return _loaded_session_api(value, None, _unreadable_sparse_history(info))


def _dump_journal_session_api(
    facts: SessionApiFactsV1 | None, handler: SerializerFunctionWrapHandler
) -> object:
    return handler(facts) if facts is None else _saved_session_api(facts, None)


# The Session API facts a journal record carries, in the saved form on disk.
JournalSessionApiFacts = Annotated[
    SessionApiFactsV1 | None,
    BeforeValidator(_load_journal_session_api),
    WrapSerializer(_dump_journal_session_api),
]


class ProjectionStateV1(_StoredModel):
    projection_state_version: Literal[1] = 1
    session_id: str
    snapshot_sequence: int = Field(ge=0)
    watermark: int = Field(ge=0)
    snapshot: StoredPublicSessionState
    session_api: SessionApiFactsV1 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    """Dumped whole; ``write_generation`` saves it with ``_saved_session_api``."""

    @field_validator("session_api", mode="before")
    @classmethod
    def _load_session_api(cls, value: object, info: ValidationInfo) -> object:
        snapshot = info.data.get("snapshot")
        return _loaded_session_api(
            value,
            snapshot if isinstance(snapshot, PublicSessionState) else None,
            _unreadable_sparse_history(info),
        )


class AppendEntryOp(_StoredModel):
    """Append one public history entry at the tail."""

    op: Literal["append_entry"] = "append_entry"
    entry: JsonObject


class ReplaceEntryOp(_StoredModel):
    """Replace the public history entry with the matching ``id`` in place."""

    op: Literal["replace_entry"] = "replace_entry"
    id: str
    entry: JsonObject


class RemoveEntryOp(_StoredModel):
    """Drop the public history entry with the matching ``id``.

    The projector removes open-effect entries when a turn completes
    (``_projection.py``); replay must reproduce that removal or a restored
    projection would keep entries the live path dropped.
    """

    op: Literal["remove_entry"] = "remove_entry"
    id: str


class SetEnvelopeOp(_StoredModel):
    """Set every public-state field except ``history.entries``.

    The envelope (session metadata, latest turn, callbacks, turn queue, history
    cursor) is ~1 KB, so carrying it whole whenever any of it changes is both
    trivially complete and negligible next to the history payload the entry ops
    keep incremental. ``state.history.entries`` is empty here; the entry ops own
    it.
    """

    op: Literal["set_envelope"] = "set_envelope"
    state: StoredPublicSessionState


class SetHistoryEntriesOp(_StoredModel):
    """Replace the whole history entry list.

    A correctness fallback for the rare advance the incremental entry ops cannot
    reconstruct by id — notably when the projector emits two entries that share
    an id (the subagent catch-up path appends an identical user message twice),
    where a by-id diff cannot tell "add a second copy" from "already present."
    Carrying the entries whole for that one advance keeps replay byte-exact; it is
    equivalent to the legacy full snapshot for entries only.
    """

    op: Literal["set_history_entries"] = "set_history_entries"
    entries: list[JsonObject]


ProjectionOp = Annotated[
    AppendEntryOp
    | ReplaceEntryOp
    | RemoveEntryOp
    | SetEnvelopeOp
    | SetHistoryEntriesOp,
    Field(discriminator="op"),
]
ProjectionDelta = tuple[ProjectionOp, ...]


def _projection_envelope(state: PublicSessionState) -> PublicSessionState:
    return state.model_copy(
        update={"history": state.history.model_copy(update={"entries": []})}
    )


def compute_projection_delta(
    prior: PublicSessionState, new: PublicSessionState
) -> ProjectionDelta:
    """Describe how ``new`` differs from ``prior`` as structured operations.

    Ops are derived from the independently authored ``new`` snapshot, so a
    forgotten mutation cannot silently vanish: ``apply_projection_delta(prior,
    delta)`` would then diverge from ``new`` and the projector's oracle test
    fails. The ordinary path handles tail changes; a changed-suffix rewrite
    handles insertion before a later entry.

    Entry ids are not guaranteed unique, so each incremental result is checked
    against ``new`` before falling back to ``set_history_entries``. For every input,
    ``apply_projection_delta(prior, compute_projection_delta(prior, new)) == new``.
    """
    prior_entries = prior.history.entries
    new_entries = new.history.entries
    tail_delta = _tail_projection_delta(prior, new)
    if tail_delta is not None:
        return tail_delta
    if has_stored_prefix(prior_entries) or has_stored_prefix(new_entries):
        # No stored chunk in common: the whole histories differ.
        return compute_projection_delta(
            _with_history(prior, materialized_history(prior_entries)),
            _with_history(new, materialized_history(new_entries)),
        )
    # The usual passes over a whole history run in C: builders replace what
    # they change, so most entries are the very objects prior holds, and only
    # the others take a Python step. A removal and the fallbacks below still
    # take a Python step per entry. The ops are the ones a step-by-step
    # comparison of every entry gives.
    prior_ids = cast(list[str], list(projection_entry_ids(prior_entries)))
    new_id_list = cast(list[str], list(projection_entry_ids(new_entries)))
    prior_by_id = dict(zip(prior_ids, prior_entries, strict=True))
    new_ids = set(new_id_list)
    entry_ops: list[ProjectionOp] = [
        RemoveEntryOp(id=entry_id)
        for entry_id in filterfalse(new_ids.__contains__, prior_ids)
    ]
    existing_entries = list(map(prior_by_id.get, new_id_list))
    for index in compress(count(), map(is_not, existing_entries, new_entries)):
        entry_id = new_id_list[index]
        entry = new_entries[index]
        existing = existing_entries[index]
        if existing is None:
            entry_ops.append(AppendEntryOp(entry=entry))
        elif existing != entry:
            entry_ops.append(ReplaceEntryOp(id=entry_id, entry=entry))
    # Duplicate IDs can emit repeated removes for one ID.
    try:
        reconstructs = same_history(
            apply_projection_delta(prior, entry_ops).history.entries, new_entries
        )
    except ValueError:
        reconstructs = False
    if (
        not reconstructs
        and len(prior_by_id) == len(prior_entries)
        and len(new_ids) == len(new_entries)
    ):
        common_prefix = 0
        for prior_entry, new_entry in zip(prior_entries, new_entries, strict=False):
            if prior_entry != new_entry:
                break
            common_prefix += 1
        entry_ops = [
            RemoveEntryOp(id=cast(str, entry.get("id")))
            for entry in prior_entries[common_prefix:]
        ]
        entry_ops.extend(
            AppendEntryOp(entry=entry) for entry in new_entries[common_prefix:]
        )
        reconstructs = same_history(
            apply_projection_delta(prior, entry_ops).history.entries, new_entries
        )
    if not reconstructs:
        entry_ops = [SetHistoryEntriesOp(entries=list(new_entries))]
    ops: list[ProjectionOp] = list(entry_ops)
    if _projection_envelope(prior) != _projection_envelope(new):
        ops.append(SetEnvelopeOp(state=_projection_envelope(new)))
    return tuple(ops)


def apply_projection_delta(
    prior: PublicSessionState, delta: Iterable[ProjectionOp]
) -> PublicSessionState:
    """Reconstruct the advanced projection by folding ``delta`` over ``prior``.

    Shared by the live projector (round-trip oracle) and journal replay so a
    delta reconstructs the same state online and on restore. A missing entry
    reference is a hard :class:`ValueError`, matching strict replay.
    """
    entries: list[JsonObject] | HistoryEntries = history_copy(prior.history.entries)
    envelope = prior
    for op in delta:
        match op:
            case AppendEntryOp(entry=entry):
                entries.append(entry)
            case ReplaceEntryOp(id=entry_id, entry=entry):
                if not replace_projection_entry(entries, entry_id, entry):
                    raise ValueError("projection delta replaces an absent entry")
            case RemoveEntryOp(id=entry_id):
                remaining = filter_entries(
                    entries,
                    lambda item, entry_id=entry_id: item.get("id") != entry_id,
                    Scope(entry_ids=frozenset({entry_id})),
                )
                if len(remaining) == len(entries):
                    raise ValueError("projection delta removes an absent entry")
                entries = remaining
            case SetHistoryEntriesOp(entries=full_entries):
                entries = list(full_entries)
            case SetEnvelopeOp(state=state):
                envelope = state
    return envelope.model_copy(
        update={"history": envelope.history.model_copy(update={"entries": entries})}
    )


def replace_projection_entry(
    entries: MutableSequence[JsonObject], entry_id: str, replacement: JsonObject
) -> bool:
    """Replace the first entry with entry_id."""
    index = entry_index(entries, entry_id)
    if index is None:
        return False
    entries[index] = replacement
    return True


def _tail_projection_delta(
    prior: PublicSessionState, new: PublicSessionState
) -> ProjectionDelta | None:
    """The delta between two histories from what follows their shared stored chunks.

    None when they share none, or when that delta names an entry the shared
    chunks also hold.
    """
    split = split_at_shared_chunks(prior.history.entries, new.history.entries)
    if split is None:
        return None
    tail_delta = compute_projection_delta(
        _with_history(prior, split.left), _with_history(new, split.right)
    )
    # An envelope op carries the state without its history, the same either way.
    return tail_delta if _delta_stays_in_tail(tail_delta, split.shared) else None


def _with_history(
    state: PublicSessionState, entries: Sequence[JsonObject]
) -> PublicSessionState:
    return state.model_copy(
        update={"history": state.history.model_copy(update={"entries": entries})}
    )


def _delta_stays_in_tail(delta: ProjectionDelta, history: HistoryEntries) -> bool:
    """Whether ``delta``, computed on the tails, means the same on the whole history.

    Its ops find entries by id, so it does unless one names an id the stored
    prefix also holds; replacing the whole list never does.
    """
    prefix_ids = prefix_facts(history).first_index
    for op in delta:
        match op:
            case SetHistoryEntriesOp():
                return False
            case ReplaceEntryOp(id=entry_id) | RemoveEntryOp(id=entry_id):
                if entry_id in prefix_ids:
                    return False
            case _:
                pass
    return True


def projection_entry_ids(entries: Iterable[JsonObject]) -> Iterator[JsonValue]:
    """Each entry's id, or None, read in C."""
    return map(dict.get, entries, repeat("id"))


class UnifiedInteropSourceV1(_StoredModel):
    backend: Literal["unified"] = "unified"
    session_id: str
    generation: Generation
    snapshot_sequence: int = Field(ge=0)


class LegacyInteropSourceV1(_StoredModel):
    backend: Literal["legacy"] = "legacy"
    session_id: str
    store_revision: str


InteropSourceV1 = Annotated[
    UnifiedInteropSourceV1 | LegacyInteropSourceV1, Field(discriminator="backend")
]


class ImportProvenanceV1(_StoredModel):
    source: InteropSourceV1
    history_sha256: Sha256
    imported_at: Timestamp


class InteropSystemMessageV1(_StoredModel):
    role: Literal["system"] = "system"
    content: list[RustTextContentBlock] = Field(min_length=1)


class InteropFileImageFallbackV1(_StoredModel):
    type: Literal["file"] = "file"
    name: str


class InteropImageContentBlockV1(RustImageContentBlock):
    # Written by earlier exporters for an image kept with its file; read only.
    # Import turns it into the embedded file image current builds store.
    file_fallback: InteropFileImageFallbackV1 | None = None


InteropContentBlockV1 = Annotated[
    RustTextContentBlock
    | InteropImageContentBlockV1
    | RustAudioContentBlock
    | RustResourceLinkContentBlock
    | RustEmbeddedResourceContentBlock,
    Field(discriminator="type"),
]


class InteropUserMessageV1(_StoredModel):
    role: Literal["user"] = "user"
    content: list[InteropContentBlockV1] = Field(min_length=1)


class InteropAssistantContentPartV1(_StoredModel):
    type: Literal["content"] = "content"
    content: InteropContentBlockV1


InteropAssistantPartV1 = Annotated[
    InteropAssistantContentPartV1 | RustReasoningPart | RustModelToolCallPart,
    Field(discriminator="type"),
]


class InteropAssistantMessageV1(_StoredModel):
    role: Literal["assistant"] = "assistant"
    parts: list[InteropAssistantPartV1] = Field(min_length=1)


class InteropToolMessageV1(_StoredModel):
    role: Literal["tool"] = "tool"
    tool_call_id: str
    name: str
    outcome: Literal["success", "failure"]
    content: list[InteropContentBlockV1]
    meta: dict[str, JsonValue] | None = Field(default=None, alias="_meta")


InteropHistoryMessageV1 = Annotated[
    InteropSystemMessageV1
    | InteropUserMessageV1
    | InteropAssistantMessageV1
    | InteropToolMessageV1,
    Field(discriminator="role"),
]
_INTEROP_HISTORY_ADAPTER = TypeAdapter(list[InteropHistoryMessageV1])
_CONTENT_PART_TYPES = {"text", "image", "audio", "resource_link", "resource"}


class CommittedHistoryV1(_StoredModel):
    interop_version: Literal[1] = 1
    source: InteropSourceV1
    history: list[InteropHistoryMessageV1]
    history_sha256: Sha256

    @model_validator(mode="after")
    def validate_fingerprint(self) -> Self:
        if self.history_sha256 != history_fingerprint(self.history):
            raise ValueError("committed history fingerprint does not match its content")
        return self


RuntimeActionV1.model_rebuild()
RuntimeStateV3.model_rebuild()


class CommandReservedPayloadV1(_StoredModel):
    client_command_id: str
    method: str
    params: dict[str, JsonValue]
    params_sha256: Sha256
    abandon_on_restart: bool = False

    @model_validator(mode="after")
    def validate_params_digest(self) -> Self:
        if self.params_sha256 != sha256_json(self.params):
            raise ValueError("command parameter digest does not match its content")
        return self


class TransitionShapeV1(_StoredModel):
    """What a transition decided, without what it decided it about.

    A digest says only that replay diverged. This says where: the directives the
    Core issued, the observations it emitted, and the turn it left behind. Every
    field is drawn from a closed protocol vocabulary, so a diagnostic may name
    them in a log or an error while conversation content stays in the store.
    """

    turn: str
    next: Literal["none", "actions"]
    directives: list[str] = Field(default_factory=list)
    observations: list[str] = Field(default_factory=list)


def transition_shape(transition: RustSessionTransition) -> TransitionShapeV1:
    directives: list[str] = []
    if isinstance(transition.next, RustActionsNextAction):
        for directive in transition.next.directives:
            match directive:
                case RustDispatchActionDirective(action=action):
                    directives.append(f"dispatch:{action.type}")
                case RustRefreshActionDirective(action=action):
                    directives.append(f"refresh:{action.type}")
                case RustKeepActionDirective():
                    directives.append("keep")
    return TransitionShapeV1(
        turn=transition.turn.status,
        next="actions"
        if isinstance(transition.next, RustActionsNextAction)
        else "none",
        directives=directives,
        observations=[observation.type for observation in transition.observations],
    )


def shape_divergence(
    recorded: TransitionShapeV1 | None, replayed: TransitionShapeV1
) -> dict[str, JsonValue]:
    """Name the parts of the decision replay did not reproduce.

    A journal written before shapes were recorded has nothing to compare, which
    the report says rather than guesses at.
    """
    if recorded is None:
        return {"recorded": None, "replayed": replayed.model_dump(mode="json")}
    differences: dict[str, JsonValue] = {}
    for field in ("turn", "next", "directives", "observations"):
        expected = getattr(recorded, field)
        actual = getattr(replayed, field)
        if expected != actual:
            differences[field] = {"recorded": expected, "replayed": actual}
    return differences


class CoreInputPayloadV1(_SettingsDocument):
    """One accepted Core input, and on a generation's first, its configuration.

    Each ``checkpoint_*`` baseline is the value in force when the generation's
    first input was applied. One left out equals the value the generation
    records for it, which is where replay reads it from instead.
    """

    input: StoredHarnessInput
    transition_sha256: Sha256
    replay_transition_sha256: Sha256 | None = None
    checkpoint_capabilities: RustHarnessCapabilitySet | None = None
    checkpoint_settings: StoredHarnessSettings | None = None
    """Settings in force when this generation's first input was applied.

    Recorded beside the capability baseline because the Core consults both to
    decide a transition, and a restoring process computes both from whatever the
    current build ships rather than from what this journal was written under.
    """

    checkpoint_plugins: list[RustPluginContextDefinition] | None = None
    """Plugin contexts in force when this generation's first input was applied."""

    checkpoint_system_instructions: str | None = None
    """System instructions in force when the first input was applied."""

    transition_shape: TransitionShapeV1 | None = None
    """The decision this input produced, for diagnosing a replay that diverges."""


class ActionIntentPayloadV1(_StoredModel):
    action_id: str
    kind: Literal[
        "completion", "tool", "hook", "process", "callback", "child", "filesystem"
    ]
    request_sha256: Sha256
    request: JsonValue
    recovery_mode: Literal[
        "reconnect_or_fail", "redeliver", "idempotent_retry", "reconcile", "fail"
    ]
    lease_id: str | None = None

    @model_validator(mode="after")
    def validate_request_digest(self) -> Self:
        if self.request_sha256 != sha256_json(self.request):
            raise ValueError("action request digest does not match its content")
        return self


class ProcessOperationDispatchedPayloadV1(_StoredModel):
    action_id: str
    manager_instance_id: str
    request_sha256: Sha256
    prepared_start: PreparedProcessStartV1 | None = None


class ProcessStateChangedPayloadV1(_StoredModel):
    process: ManagedProcessV1


class ProcessNotificationSubmittedPayloadV1(_StoredModel):
    process_id: str
    notification_id: str


class ActionResultPayloadV1(_StoredModel):
    action_id: str
    state: Literal["succeeded", "failed"]
    result: JsonValue
    # Left out when absent, so a result without one keeps the journal shape it had.
    approval: ApprovalRecordV1 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class CallbackRegisteredPayloadV1(_StoredModel):
    callback_id: str
    kind: str
    routing: dict[str, JsonValue]


class CallbackResolvedPayloadV1(_StoredModel):
    callback_id: str
    state: Literal["resolved", "failed"]
    result: JsonValue


class ReceiptSucceededPayloadV1(_StoredModel):
    client_command_id: str
    response: JsonValue


class ReceiptFailedPayloadV1(_StoredModel):
    client_command_id: str
    reason: str


class ProjectionAdvancedPayloadV1(_StoredModel):
    watermark: int = Field(ge=0)
    snapshot: StoredPublicSessionState


class ProjectionDeltaPayloadV1(_StoredModel):
    watermark: int = Field(ge=0)
    delta: ProjectionDelta
    session_api: JournalSessionApiFacts = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SessionRelocatedPayloadV1(_StoredModel):
    metadata: SessionMetadataV1
    plugin_lock: PluginLockV1
    watermark: int = Field(ge=0)
    delta: ProjectionDelta


class _JournalRecordBase(_StoredModel):
    recovery_journal_record_version: Literal[1] = 1
    sequence: int = Field(ge=1)
    previous_record_sha256: Sha256 | None
    record_sha256: Sha256


class CommandReservedRecordV1(_JournalRecordBase):
    type: Literal["command_reserved"] = "command_reserved"
    payload: CommandReservedPayloadV1


class CoreInputRecordV1(_JournalRecordBase):
    type: Literal["core_input"] = "core_input"
    payload: CoreInputPayloadV1


class ActionIntentRecordV1(_JournalRecordBase):
    type: Literal["action_intent"] = "action_intent"
    payload: ActionIntentPayloadV1


class ActionResultRecordV1(_JournalRecordBase):
    type: Literal["action_result"] = "action_result"
    payload: ActionResultPayloadV1


class ProcessOperationDispatchedRecordV1(_JournalRecordBase):
    type: Literal["process_operation_dispatched"] = "process_operation_dispatched"
    payload: ProcessOperationDispatchedPayloadV1


class ProcessStateChangedRecordV1(_JournalRecordBase):
    type: Literal["process_state_changed"] = "process_state_changed"
    payload: ProcessStateChangedPayloadV1


class ProcessNotificationSubmittedRecordV1(_JournalRecordBase):
    type: Literal["process_notification_submitted"] = "process_notification_submitted"
    payload: ProcessNotificationSubmittedPayloadV1


class CallbackRegisteredRecordV1(_JournalRecordBase):
    type: Literal["callback_registered"] = "callback_registered"
    payload: CallbackRegisteredPayloadV1


class CallbackResolvedRecordV1(_JournalRecordBase):
    type: Literal["callback_resolved"] = "callback_resolved"
    payload: CallbackResolvedPayloadV1


class ReceiptSucceededRecordV1(_JournalRecordBase):
    type: Literal["receipt_succeeded"] = "receipt_succeeded"
    payload: ReceiptSucceededPayloadV1


class ReceiptFailedRecordV1(_JournalRecordBase):
    type: Literal["receipt_failed"] = "receipt_failed"
    payload: ReceiptFailedPayloadV1


class ProjectionAdvancedRecordV1(_JournalRecordBase):
    type: Literal["projection_advanced"] = "projection_advanced"
    payload: ProjectionAdvancedPayloadV1


class ProjectionDeltaRecordV1(_JournalRecordBase):
    type: Literal["projection_delta"] = "projection_delta"
    payload: ProjectionDeltaPayloadV1


class SessionRelocatedRecordV1(_JournalRecordBase):
    type: Literal["session_relocated"] = "session_relocated"
    payload: SessionRelocatedPayloadV1


JournalRecordV1 = Annotated[
    CommandReservedRecordV1
    | CoreInputRecordV1
    | ActionIntentRecordV1
    | ActionResultRecordV1
    | ProcessOperationDispatchedRecordV1
    | ProcessStateChangedRecordV1
    | ProcessNotificationSubmittedRecordV1
    | CallbackRegisteredRecordV1
    | CallbackResolvedRecordV1
    | ReceiptSucceededRecordV1
    | ReceiptFailedRecordV1
    | ProjectionAdvancedRecordV1
    | ProjectionDeltaRecordV1
    | SessionRelocatedRecordV1,
    Field(discriminator="type"),
]

_JOURNAL_RECORD_ADAPTER = TypeAdapter(JournalRecordV1)
_PAYLOAD_TYPES: dict[str, type[_StoredModel]] = {
    "command_reserved": CommandReservedPayloadV1,
    "core_input": CoreInputPayloadV1,
    "action_intent": ActionIntentPayloadV1,
    "action_result": ActionResultPayloadV1,
    "process_operation_dispatched": ProcessOperationDispatchedPayloadV1,
    "process_state_changed": ProcessStateChangedPayloadV1,
    "process_notification_submitted": ProcessNotificationSubmittedPayloadV1,
    "callback_registered": CallbackRegisteredPayloadV1,
    "callback_resolved": CallbackResolvedPayloadV1,
    "receipt_succeeded": ReceiptSucceededPayloadV1,
    "receipt_failed": ReceiptFailedPayloadV1,
    "projection_advanced": ProjectionAdvancedPayloadV1,
    "projection_delta": ProjectionDeltaPayloadV1,
    "session_relocated": SessionRelocatedPayloadV1,
}


class LogPointerV1(_StoredModel):
    """``CURRENT`` of a log session: written once, when the log starts."""

    store_format: Literal["mistral.vibe.unified-session-store/v1"] = STORE_FORMAT
    store_format_minor: int = Field(ge=_LOG_LAYOUT_MINOR)
    session_id: str
    layout: Literal["log"]

    @classmethod
    def describes(cls, document: JsonValue) -> bool:
        return isinstance(document, dict) and document.get("layout") == "log"


class LogParentV1(_StoredModel):
    session_id: str
    log_id: str
    end_sequence: int = Field(ge=1)
    end_offset: int = Field(ge=0)
    kind: Literal["fork", "continuation"]


class LegacyBaseV1(_StoredModel):
    generation: Generation
    manifest_sha256: Sha256


class LogHeaderPayloadV1(_StoredModel):
    log_id: str
    session_id: str
    created_at: Timestamp
    parent: LogParentV1 | None = None
    legacy_base: LegacyBaseV1 | None = None


class LogCheckpointPayloadV1(_StoredModel):
    """A generation published by appending: its documents live in the
    content-addressed ``documents/`` and its sequence is the record's own.
    """

    kind: str
    created_at: Timestamp
    execution_state: Literal["quiescent", "recoverable"]
    checkpoint: StoredCheckpointV1
    runtime_state: StoredFileV1
    projection_state: StoredFileV1
    # A rewind is the checkpoint of the rewound state: its records after this
    # cutoff stay in the log but no longer count.
    cutoff_sequence: int | None = Field(default=None, ge=1)


class LogTurnPayloadV1(_StoredModel):
    turn_id: str
    status: str


class LogHeaderRecordV1(_JournalRecordBase):
    type: Literal["log_header"] = "log_header"
    payload: LogHeaderPayloadV1


class LogCheckpointRecordV1(_JournalRecordBase):
    type: Literal["checkpoint"] = "checkpoint"
    payload: LogCheckpointPayloadV1


class LogTurnRecordV1(_JournalRecordBase):
    type: Literal["turn"] = "turn"
    payload: LogTurnPayloadV1


type _LogRecord = (
    JournalRecordV1 | LogHeaderRecordV1 | LogCheckpointRecordV1 | LogTurnRecordV1
)


_LOG_RECORD_ADAPTER: TypeAdapter[_LogRecord] = TypeAdapter(
    Annotated[
        CommandReservedRecordV1
        | CoreInputRecordV1
        | ActionIntentRecordV1
        | ActionResultRecordV1
        | ProcessOperationDispatchedRecordV1
        | ProcessStateChangedRecordV1
        | ProcessNotificationSubmittedRecordV1
        | CallbackRegisteredRecordV1
        | CallbackResolvedRecordV1
        | ReceiptSucceededRecordV1
        | ReceiptFailedRecordV1
        | ProjectionAdvancedRecordV1
        | ProjectionDeltaRecordV1
        | SessionRelocatedRecordV1
        | LogHeaderRecordV1
        | LogCheckpointRecordV1
        | LogTurnRecordV1,
        Field(discriminator="type"),
    ]
)
_LOG_RECORD_TYPES = frozenset({*_PAYLOAD_TYPES, "log_header", "checkpoint", "turn"})


def _log_checkpoint_manifest(
    session_id: str, record: LogCheckpointRecordV1
) -> GenerationManifestV1:
    """The generation a checkpoint publishes, as the rest of the store sees one.

    Its journal is the log after it, so the segment it names exists nowhere.
    """
    payload = record.payload
    return GenerationManifestV1(
        session_id=session_id,
        generation=f"{record.sequence:016d}",
        created_at=payload.created_at,
        snapshot_sequence=record.sequence,
        execution_state=payload.execution_state,
        checkpoint=payload.checkpoint,
        runtime_state=payload.runtime_state,
        projection_state=payload.projection_state,
        recovery_journal_segment=RecoveryJournalSegmentV1(
            path=f"journal/{record.sequence + 1:016d}.jsonl",
            first_sequence=record.sequence + 1,
        ),
    )


@dataclass(frozen=True, slots=True)
class CommandReservation:
    newly_reserved: bool
    completed: bool = False
    response: JsonValue = None


@dataclass(frozen=True, slots=True)
class PendingInternalCommand:
    client_command_id: str
    method: str
    params: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class OrphanedInternalCommand:
    """A reservation whose command no reader can reconstruct or resume.

    Its caller is long gone and its content is unavailable, so the only way out
    is to settle the receipt as failed: leaving it reserved holds the store off
    quiescence for the rest of the session's life.
    """

    client_command_id: str
    reason: str


def restore_core_from_checkpoint(
    config: RustHarnessConfig,
    checkpoint: dict[str, JsonValue],
    *,
    resume_input_id: int = 0,
    moved_from: RustHarnessConfig | None = None,
) -> HarnessSession:
    """Build a Core from a configuration and a checkpoint, reading nothing from disk.

    The checkpoint holds no delivery state, so `resume_input_id` is the last input ID
    the Runtime durably accepted for this session; zero starts a fresh sequence. The
    Core still opens with a full model-input replacement either way.

    `moved_from` is the configuration the checkpoint was taken under, when it differs
    from `config`: Core then moves the context onto `config` by the rule a
    reconfiguration applies. The move reads only its context settings, so only those
    are sent, leaving unset fields out: Core reads a missing field as its default,
    where a `null` would be refused by a field that is not optional.
    """
    return HarnessSession.restore(
        config.model_dump_json(by_alias=True, exclude_none=False),
        canonical_json(checkpoint).decode(),
        resume_input_id,
        None
        if moved_from is None
        else moved_from.settings.context.model_dump_json(
            by_alias=True, exclude_none=True
        ),
    )


@dataclass(frozen=True, slots=True)
class StoredSession:
    manifest: GenerationManifestV1
    checkpoint: dict[str, JsonValue]
    runtime_state: RuntimeStateV3
    projection_state: ProjectionStateV1
    journal: tuple[JournalRecordV1, ...]
    store_format_minor: int
    """The minor the store's pointer records, which bounds the readers it admits."""

    published_runtime_state: RuntimeStateV3 | None = None
    """The generation's own Runtime state, before its journal was folded in.

    ``runtime_state`` is the effective state, which is what nearly every reader
    wants. Folding a prefix of the journal instead needs the state the fold
    started from, which only this records.
    """

    published_projection_state: ProjectionStateV1 | None = None
    """The generation's own projection, before its journal was folded in."""

    is_log: bool = False
    """A newer build keeps this session as a log: read-only here."""

    def with_history(self, entries: list[JsonObject]) -> StoredSession:
        """This session with ``entries`` as its history, in effect and as published."""

        def replaced(projection: ProjectionStateV1) -> ProjectionStateV1:
            snapshot = projection.snapshot
            return projection.model_copy(
                update={
                    "snapshot": snapshot.model_copy(
                        update={
                            "history": snapshot.history.model_copy(
                                update={"entries": entries}
                            )
                        }
                    )
                }
            )

        published = self.published_projection_state
        return _dataclass_replace(
            self,
            projection_state=replaced(self.projection_state),
            published_projection_state=(
                None
                if published is None
                else replaced(published)
                if published is self.projection_state or not self.journal
                else published
            ),
        )

    @property
    def interop_export(self) -> CommittedHistoryV1 | None:
        """The cross-harness view of this generation, for the rare reader that wants one.

        Derived on demand rather than held: only a fork or a migration asks for
        it, while every publication would otherwise have to write it. Deriving it
        costs a pass over the transcript, so callers that use it twice should
        hold onto the result.
        """
        if self.manifest.execution_state != "quiescent":
            return None
        return committed_history_from_checkpoint(
            UnifiedInteropSourceV1(
                session_id=self.manifest.session_id,
                generation=self.manifest.generation,
                snapshot_sequence=self.manifest.snapshot_sequence,
            ),
            self.checkpoint,
        )

    @property
    def interop_history(self) -> list[InteropHistoryMessageV1] | None:
        """`interop_export`'s history, without the fingerprint that digests it all."""
        if self.manifest.execution_state != "quiescent":
            return None
        return history_from_checkpoint(self.checkpoint)

    def restore_core(self, config: RustHarnessConfig) -> HarnessSession:
        core, _transitions = self.restore_core_with_transitions(config)
        return core

    @property
    def _checkpoint_payload(self) -> CoreInputPayloadV1 | None:
        """The payload carrying this generation's configuration baseline."""
        return next(
            (
                record.payload
                for record in self.journal
                if isinstance(record, CoreInputRecordV1)
            ),
            None,
        )

    @property
    def checkpoint_capabilities(self) -> RustHarnessCapabilitySet | None:
        """Capabilities in force when this generation's first input was applied.

        The generation's own stamp answers when its first input left the
        baseline out, and when a fold left no input at all.
        """
        payload = self._checkpoint_payload
        if payload is None or payload.checkpoint_capabilities is None:
            return self.runtime_state.core_capabilities
        return payload.checkpoint_capabilities

    @property
    def checkpoint_settings(self) -> RustHarnessSettings | None:
        """Settings in force when this generation's first input was applied."""
        payload = self._checkpoint_payload
        if payload is None or payload.checkpoint_settings is None:
            return self.runtime_state.core_settings
        return payload.checkpoint_settings

    @property
    def checkpoint_plugins(self) -> list[RustPluginContextDefinition] | None:
        """Plugin contexts in force when this generation's first input was applied."""
        payload = self._checkpoint_payload
        if payload is None or payload.checkpoint_plugins is None:
            return self.runtime_state.core_plugins
        return payload.checkpoint_plugins

    @property
    def checkpoint_system_instructions(self) -> str | None:
        """System instructions in force when the first input was applied."""
        payload = self._checkpoint_payload
        if payload is None or payload.checkpoint_system_instructions is None:
            return self.runtime_state.core_system_instructions
        return payload.checkpoint_system_instructions

    def replay_config(self, config: RustHarnessConfig) -> RustHarnessConfig:
        """Restate the configuration this generation's journal was written under.

        The Core decides a transition from its state and its configuration, so a
        replay that supplies the restoring process's configuration asks it to
        reach a recorded decision from inputs that never produced it. Each
        dimension the journal pinned is restored here; a dimension no baseline
        names stays as the caller supplied it, which is all an older journal can
        offer.
        """
        pinned: dict[str, Any] = {}
        if self.runtime_state.core_task_id is not None:
            pinned["task_id"] = self.runtime_state.core_task_id
        if self.checkpoint_capabilities is not None:
            pinned["capabilities"] = _with_dropped_integration_tools_restricted(
                self.checkpoint_capabilities, config.capabilities
            )
        if self.checkpoint_settings is not None:
            pinned["settings"] = self.checkpoint_settings
        if self.checkpoint_plugins is not None:
            pinned["plugins"] = list(self.checkpoint_plugins)
        if self.checkpoint_system_instructions is not None:
            pinned["system_instructions"] = self.checkpoint_system_instructions
        return config.model_copy(update=pinned, deep=True) if pinned else config

    def replayed_capabilities(
        self, fallback: RustHarnessCapabilitySet
    ) -> RustHarnessCapabilitySet:
        """Return the capability set in force after this generation's journal."""
        capabilities = self.checkpoint_capabilities or fallback
        for record in self.journal:
            if not isinstance(record, CoreInputRecordV1):
                continue
            command = record.payload.input.command
            if not isinstance(command, RustReconfigureEvent):
                continue
            for change in command.changes:
                if isinstance(change, RustCapabilitiesChange):
                    capabilities = change.value
        return capabilities

    def replayed_config(self, config: RustHarnessConfig) -> RustHarnessConfig:
        """Return the configuration in force after this generation's journal.

        The pinned baseline states where the journal began; its reconfigure
        inputs state every change the Core accepted since. A Runtime restored
        from this holds the configuration its replayed Core is actually running.
        """
        replayed = self.replay_config(config)
        updates: dict[str, Any] = {}
        for record in self.journal:
            if not isinstance(record, CoreInputRecordV1):
                continue
            command = record.payload.input.command
            if not isinstance(command, RustReconfigureEvent):
                continue
            for change in command.changes:
                match change:
                    case RustCapabilitiesChange(value=value):
                        updates["capabilities"] = (
                            _with_dropped_integration_tools_restricted(
                                value, config.capabilities
                            )
                        )
                    case RustSettingsChange(value=value):
                        updates["settings"] = value
                    case RustPluginsChange(value=value):
                        updates["plugins"] = list(value)
                    case RustSystemInstructionsChange(value=value):
                        updates["system_instructions"] = value
        return replayed.model_copy(update=updates, deep=True) if updates else replayed

    def truncated_at(self, sequence: int) -> StoredSession:
        """This generation with every record from ``sequence`` onward dropped.

        Replay is a fold, so a prefix of the journal is itself a consistent
        state: the one the session held just before the record that no longer
        replays. Everything after it stays on disk under the previous
        generation until the store collects it.
        """
        prefix = tuple(record for record in self.journal if record.sequence < sequence)
        base_runtime = self.published_runtime_state
        base_projection = self.published_projection_state
        if base_runtime is None or base_projection is None:
            raise HarnessInvalidSessionStoreError(
                self.manifest.session_id,
                "generation was read without its published state",
            )
        runtime_state, projection_state = _apply_journal(
            base_runtime, base_projection, prefix
        )
        return StoredSession(
            manifest=self.manifest,
            checkpoint=self.checkpoint,
            runtime_state=runtime_state,
            projection_state=projection_state,
            journal=prefix,
            store_format_minor=self.store_format_minor,
            published_runtime_state=base_runtime,
            published_projection_state=base_projection,
            is_log=self.is_log,
        )

    def settled_prefix(self) -> StoredSession | None:
        """This generation cut at the last record after which no turn or
        action was left, or None when even the generation itself left one.

        For a session no process can carry on: the unsettled tail is dropped,
        and everything that settled before it is kept. Running background
        processes do not count: they keep no turn open.
        """
        if not self.runtime_state.unsettled_work(besides_running_processes=True):
            return self
        base_runtime = self.published_runtime_state
        base_projection = self.published_projection_state
        if base_runtime is None or base_projection is None:
            return None
        runtime, projection = base_runtime, base_projection
        settled = (
            None if base_runtime.unsettled_work(besides_running_processes=True) else 0
        )
        for index, record in enumerate(self.journal):
            runtime, projection = _apply_journal(runtime, projection, (record,))
            if not runtime.unsettled_work(besides_running_processes=True):
                settled = index + 1
        if settled is None:
            return None
        return self.truncated_at(self.journal[settled].sequence)

    def restore_core_with_transitions(
        self, config: RustHarnessConfig
    ) -> tuple[HarnessSession, tuple[RustSessionTransition, ...]]:
        checkpoint_capabilities = self.checkpoint_capabilities
        replay_config = self.replay_config(config)
        core = restore_core_from_checkpoint(
            replay_config,
            self.checkpoint,
            resume_input_id=self.runtime_state.core_last_input_id,
        )
        transitions: list[RustSessionTransition] = []
        performed_after = _actions_performed_after_each_core_input(self.journal)
        # pre_agent_turn Hooks whose Turn start the replayed journal will not report
        # with their answer: those whose request replay reported a start its record
        # lacks, and those already pending in the checkpoint. Core reports the start
        # with the request, so a checkpoint taken while the Hook was pending already
        # holds it; a Core before ADR 0046 recorded it with the answer instead.
        hooks_started_on_replay: set[str] = {
            action.action_id
            for action in RustSessionInspection.model_validate_json(
                core.inspect()
            ).pending_actions
            if isinstance(action, RustPendingHookCallAction)
            and action.hook == "pre_agent_turn"
        }
        for record in self.journal:
            if not isinstance(record, CoreInputRecordV1):
                continue
            replayed_input = _with_dropped_integration_tools_restricted_in_input(
                record.payload.input, config.capabilities
            )
            result = parse_apply_result(
                core.apply(
                    canonical_json(
                        replayed_input.model_dump(mode="json", by_alias=True)
                    ).decode()
                )
            )
            if isinstance(
                result, RustAcceptedApplyResult
            ) and _transition_matches_recorded_digest(
                result.transition, record.payload, self.runtime_state.actions
            ):
                transitions.append(result.transition)
                continue
            if isinstance(
                result, RustAcceptedApplyResult
            ) and _transition_matches_recorded_decision(
                result.transition,
                record.payload,
                self.runtime_state.actions,
                performed_after.get(record.sequence, ()),
                hooks_started_on_replay,
            ):
                transitions.append(result.transition)
                # Logged as it is accepted: a later divergence truncates the
                # session, and this is the only trace of what replay let through.
                logger.warning(
                    "Core replay accepted a record whose transition digest differs but whose decision matches",
                    extra={
                        "session_id": self.manifest.session_id,
                        "sequence": record.sequence,
                    },
                )
                continue
            divergence: dict[str, JsonValue] = (
                shape_divergence(
                    record.payload.transition_shape, transition_shape(result.transition)
                )
                if isinstance(result, RustAcceptedApplyResult)
                else {"rejected": result.rejection.code}
            )
            core.close()
            error = HarnessReplayDivergenceError(
                self.manifest.session_id, record.sequence
            )
            if error.details is not None:
                # Without this the only report is "diverged at N", and naming the
                # differing decision has so far meant re-recording the run by hand.
                error.details["divergence"] = divergence
                if checkpoint_capabilities is None:
                    error.details["capabilities_required"] = True
            raise error
        return core, tuple(transitions)


class SessionLease:
    # The on-disk lease format (active/, {id}.lock, the .registry lock) is
    # public: the Vibe app server reads it to tell which sessions a live
    # process holds. Keep it stable, or change that reader with it.

    def __init__(self, root: Path, session_id: str) -> None:
        _validate_session_id(session_id)
        self._path = root / "active" / f"{session_id}.lock"
        self._diagnostic_path = root / "active" / f"{session_id}.lock.json"
        self._session_id = session_id
        self._file: Any | None = None

    @property
    def path(self) -> Path:
        return self._path

    @property
    def diagnostic_path(self) -> Path:
        return self._diagnostic_path

    @property
    def held(self) -> bool:
        return self._file is not None

    def acquire(self) -> Self:
        if self._file is not None:
            raise RuntimeError("session lease is already acquired")
        _reject_symlink_components(self._path.parents[1], self._path.parent)
        self._path.parent.mkdir(
            mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True
        )
        with _lease_directory_lock(self._path.parent):
            _sweep_once(self._path.parent)
            self._path.touch(mode=0o600, exist_ok=True)
            file = self._path.open("a+b")
            try:
                _acquire_file_lock(file)
            except BlockingIOError as exc:
                file.close()
                raise HarnessSessionBusyError(
                    self._session_id,
                    process_id=_lease_holder_process_id(self._diagnostic_path),
                ) from exc
            except BaseException:
                file.close()
                raise
            try:
                diagnostic = {
                    "lease_version": 1,
                    "session_id": self._session_id,
                    "process_id": os.getpid(),
                    "acquired_at": _timestamp(),
                }
                # The diagnostic sits beside the lock, not inside it: Windows
                # byte-range locks make the lock file unreadable while held.
                # Readers must tolerate a torn read during acquire.
                self._diagnostic_path.touch(mode=0o600, exist_ok=True)
                with self._diagnostic_path.open("wb") as diagnostic_file:
                    diagnostic_file.write(canonical_json(diagnostic) + b"\n")
                    diagnostic_file.flush()
                    os.fsync(diagnostic_file.fileno())
            except BaseException:
                # A lease that cannot publish its diagnostic is not acquired:
                # undo the lock so the caller can retry. BaseException, not
                # OSError: the guarded block also runs non-OS code (_timestamp,
                # getpid, canonical_json), and a Ctrl-C there must roll back too —
                # _lease_directory_lock uses the same width for that reason.
                # The unlock can itself fail on Windows; the close must still
                # run — closing the descriptor releases the OS-level lock on
                # every platform, so the lease cannot stay stuck.
                try:
                    _release_file_lock(file)
                finally:
                    file.close()
                with suppress(OSError):
                    self._path.unlink(missing_ok=True)
                raise
            self._file = file
        return self

    def release(self) -> None:
        if self._file is None:
            return
        file = self._file
        self._file = None
        try:
            with _lease_directory_lock(self._path.parent):
                try:
                    _release_file_lock(file)
                finally:
                    file.close()
                # An out-of-band reader can hold either file open on Windows and
                # make unlink fail; leftovers are harmless (the next acquire
                # reuses the lock file and overwrites the diagnostic).
                with suppress(OSError):
                    self._path.unlink(missing_ok=True)
                with suppress(OSError):
                    self._diagnostic_path.unlink(missing_ok=True)
        finally:
            if not file.closed:
                try:
                    _release_file_lock(file)
                except OSError:
                    pass
                finally:
                    file.close()

    def __enter__(self) -> Self:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


def session_is_live(root: Path, session_id: str) -> bool:
    """Best-effort probe: does a live process currently hold this session's lease?

    Lets a passive reader tell a crashed session (whose file lock the OS
    dropped on exit) from one that another app-server or CLI instance is
    driving. Takes the lease non-blockingly and never writes or removes the
    lock file, so it cannot disturb the owner; a missing or unheld lock
    reports the session not live.
    """
    _validate_session_id(session_id)
    directory = root / "active"
    path = directory / f"{session_id}.lock"
    try:
        with _lease_directory_lock(directory), path.open("r+b") as file:
            try:
                _acquire_file_lock(file, blocking=False)
            except BlockingIOError:
                return True
            _release_file_lock(file)
            return False
    except (BlockingIOError, PermissionError):
        # Registry lock held past its retry budget, or lease-file access
        # denied. Report live — the fail-safe direction: callers only skip
        # idle cleanup for live sessions.
        return True
    except OSError:
        return False


def sweep_session_leases(root: Path) -> dict[str, int | None]:
    """Map each held session to its holder's process ID, deleting unheld lease files."""
    directory = root / "active"
    if not directory.is_dir():
        return {}
    with _lease_directory_lock(directory):
        return _sweep_lease_directory(directory)


def _sweep_lease_directory(directory: Path) -> dict[str, int | None]:
    # Callers hold the lock owners acquire under, so an unheld file stays unheld.
    names = [entry.name for entry in os.scandir(directory)]
    held = {
        session_id: _lease_holder_process_id(directory / f"{session_id}.lock.json")
        for name in names
        if name.endswith(".lock")
        and (session_id := _lease_file_session_id(name)) is not None
        and _lease_is_held(directory / name)
    }
    for name in names:
        session_id = _lease_file_session_id(name)
        if session_id is None or session_id in held:
            continue
        with suppress(OSError):
            (directory / name).unlink(missing_ok=True)
    return held


def _sweep_once(directory: Path) -> None:
    # Only sweeps delete killed processes' leases; each process sweeps on first acquire.
    if directory in _SWEPT_LEASE_DIRECTORIES:
        return
    _SWEPT_LEASE_DIRECTORIES.add(directory)
    with suppress(OSError):
        _sweep_lease_directory(directory)


def _lease_file_session_id(name: str) -> str | None:
    for suffix in (".lock.json", ".lock"):
        if not name.endswith(suffix):
            continue
        session_id = name.removesuffix(suffix)
        return session_id if _SESSION_ID_PATTERN.fullmatch(session_id) else None
    return None


def _lease_is_held(path: Path) -> bool:
    # Errors count as held: deleting a held lease file would allow a second owner.
    try:
        file = path.open("r+b")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    with file:
        try:
            _acquire_file_lock(file, blocking=False)
        except OSError:
            return True
        with suppress(OSError):
            _release_file_lock(file)
    return False


def _lease_holder_process_id(diagnostic_path: Path) -> int | None:
    try:
        diagnostic = json.loads(diagnostic_path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(diagnostic, dict):
        return None
    process_id = cast(dict[str, object], diagnostic).get("process_id")
    if isinstance(process_id, bool) or not isinstance(process_id, int):
        return None
    return process_id if process_id > 0 else None


@dataclass(frozen=True, slots=True)
class ProjectionTail:
    """The newest public history of a stored session, read without a full load.

    ``projection_state`` is the published projection with its history cut to
    at most the requested number of newest entries, and without Session API
    facts: those are read against the whole history.
    """

    projection_state: ProjectionStateV1
    session_metadata: SessionMetadataV1
    before: str | None
    """Id of the newest entry older than the tail, or None when the tail is all of it."""
    is_log: bool = False
    subagents: SubagentRuntimeState | None = None
    """The subagent records of the session's Runtime state."""


@dataclass(frozen=True, slots=True)
class HeldGeneration:
    session: StoredSession
    current_sha256: str
    journal_path: str
    journal_size: int
    journal_mtime_ns: int


@dataclass(frozen=True, slots=True)
class _GenerationCacheKey:
    """On-disk identity of a loaded generation.

    ``CURRENT`` is a couple of hundred bytes and the journal check is a single
    ``lstat``, so revalidating a cached load costs a handful of syscalls instead
    of reparsing and revalidating megabytes of snapshot and journal JSON.
    """

    current: bytes
    journal_path: Path
    journal_size: int
    journal_mtime_ns: int
    log_names: tuple[str, ...] = ()
    """A log session's logs: a new one makes the cached load stale."""


@dataclass(frozen=True, slots=True)
class _CachedGeneration:
    key: _GenerationCacheKey
    session: StoredSession


@dataclass(frozen=True, slots=True)
class _CachedTail:
    key: _GenerationCacheKey
    entries: int
    tail: ProjectionTail


@dataclass(frozen=True, slots=True)
class _Chunk:
    items: list[JsonValue]
    sha256: str
    sealed: bool
    body: bytes | None
    """Encoded contents, or none when the chunk was reused and never re-encoded."""
    stored: StoredHistoryChunk | None = None
    """The history chunk a lazy load left on disk; ``items`` is then empty."""

    def contents(self) -> list[JsonValue]:
        if self.stored is not None:
            return cast(list[JsonValue], self.stored.items())
        return self.items


@dataclass(frozen=True, slots=True)
class _ChunkPlan:
    """How one publication split a transcript, kept so the next can reuse it."""

    chunks: tuple[_Chunk, ...]

    @property
    def digests(self) -> tuple[str, ...]:
        return tuple(chunk.sha256 for chunk in self.chunks)


@dataclass(frozen=True, slots=True)
class ChunkPublicationStats:
    """What one publication had to add to the chunk pool.

    ``written`` staying near zero as a session grows is the whole point of the
    pool, so logging it is what would catch a workload whose transcript is
    rewritten rather than appended to.
    """

    written: int = 0
    reused: int = 0
    bytes_written: int = 0
    sealed: int = 0
    reused_compressed_only: int = 0

    def __add__(self, other: ChunkPublicationStats) -> ChunkPublicationStats:
        return ChunkPublicationStats(
            written=self.written + other.written,
            reused=self.reused + other.reused,
            bytes_written=self.bytes_written + other.bytes_written,
            sealed=self.sealed + other.sealed,
            reused_compressed_only=self.reused_compressed_only
            + other.reused_compressed_only,
        )


class _ChunkBodies:
    """Verified chunk bodies of every store of the process, under one budget.

    A store sees only the bodies it read itself, as when each had its own pool,
    but the encoded twins of what the held sessions also hold decoded no longer
    add up per session. The least recently used bodies go first, whichever store
    holds them.

    A store gives its bodies back with ``release`` when it is deleted or dropped.
    One that is collected without that does so through ``retire``, which never
    waits for the lock: the collector may run it inside one of this pool's own
    operations, or while another thread is in one. It drops the bodies at once
    when the lock is free, and otherwise the operation that holds it does as it
    lets go.
    """

    def __init__(self, budget: int = _CHUNK_CACHE_BYTES) -> None:
        self._budget = budget
        self._bodies: OrderedDict[tuple[int, str], bytes] = OrderedDict()
        self._digests: dict[int, set[str]] = {}
        self._size = 0
        self._lock = Lock()
        self._owners = count()
        self._retired: deque[int] = deque()

    @property
    def size(self) -> int:
        with self._lock:
            self._drop_retired()
            size = self._size
        self._flush()
        return size

    def owner(self) -> int:
        with self._lock:
            owner = next(self._owners)
        self._flush()
        return owner

    def get(self, owner: int, digest: str) -> bytes | None:
        with self._lock:
            self._drop_retired()
            body = self._bodies.get((owner, digest))
            if body is not None:
                self._bodies.move_to_end((owner, digest))
        self._flush()
        return body

    def admit(self, owner: int, digest: str, body: bytes) -> None:
        self._admit(owner, digest, body)
        self._flush()

    def _admit(self, owner: int, digest: str, body: bytes) -> None:
        key = (owner, digest)
        with self._lock:
            self._drop_retired()
            if len(body) > self._budget or key in self._bodies:
                return
            self._bodies[key] = body
            self._digests.setdefault(owner, set()).add(digest)
            self._size += len(body)
            while self._size > self._budget:
                evicted, dropped = self._bodies.popitem(last=False)
                self._digests[evicted[0]].discard(evicted[1])
                self._size -= len(dropped)

    def release(self, owner: int) -> None:
        with self._lock:
            self._release(owner)
        self._flush()

    def retire(self, owner: int) -> None:
        self._retired.append(owner)
        self._flush()

    def _flush(self) -> None:
        while self._retired and self._lock.acquire(blocking=False):
            try:
                self._drop_retired()
            finally:
                self._lock.release()

    def _drop_retired(self) -> None:
        while self._retired:
            self._release(self._retired.popleft())

    def _release(self, owner: int) -> None:
        for digest in self._digests.pop(owner, ()):
            self._size -= len(self._bodies.pop((owner, digest)))


_CHUNK_BODIES = _ChunkBodies()


class _ChunkCache:
    """One store's view of the process's pool of verified chunk bodies.

    Hands back bytes rather than parsed items so callers cannot alias each
    other's transcripts through the cache.
    """

    def __init__(self) -> None:
        self._bodies = _CHUNK_BODIES
        self._owner = self._bodies.owner()
        weakref.finalize(self, self._bodies.retire, self._owner)

    def read(self, chunk_root: Path, digest: str, *, keep: bool = True) -> bytes:
        """The verified body; ``keep`` pools it for the next read, which a load
        that decodes the body and keeps the items has no use for.
        """
        cached = self._bodies.get(self._owner, digest)
        if cached is not None:
            return cached
        body = _read_pooled_chunk(chunk_root, digest)
        if _sha256(body) != digest:
            raise ValueError(f"stored chunk digest mismatch: {digest}")
        if keep:
            self._bodies.admit(self._owner, digest, body)
        return body

    def release(self) -> None:
        self._bodies.release(self._owner)


@dataclass(frozen=True, slots=True)
class HistoryLoadPolicy:
    # A load keeps at least this many of the newest entries in memory: the page
    # clients read first, and where a turn adds its own. The older entries stay
    # on disk, so this sets the memory a resumed session holds. Below the page
    # clients read (500 entries), each page read rereads stored chunks.
    loaded_tail_entries: int = 500

    def __post_init__(self) -> None:
        if self.loaded_tail_entries < 1:
            raise ValueError("loaded_tail_entries must be at least 1")


@dataclass(frozen=True, slots=True)
class SessionRemnantInfo:
    """Metadata recovered from a session directory whose `CURRENT` is missing."""

    is_local_harness: bool
    has_logs: bool
    is_subagent: bool
    planned_children: tuple[str, ...]


class UnifiedSessionStore:  # noqa: PLR0904 - cohesive session store surface
    def __init__(
        self,
        root: Path,
        session_id: str,
        *,
        lease: SessionLease | None = None,
        on_cached: Callable[[HeldGeneration], None] | None = None,
        history_policy: HistoryLoadPolicy | None = None,
    ) -> None:
        """``on_cached`` is told each generation this store's writes leave in
        its cache while it holds the lease, on the writing thread.
        """
        _validate_session_id(session_id)
        if lease is not None and lease.path != SessionLease(root, session_id).path:
            raise ValueError("session lease belongs to another session")
        self.root = root
        self.session_id = session_id
        self.session_root = root / "unified" / session_id
        # Every writer holds the lease, so while this store holds it nothing else
        # can move the generation or journal its cache was read from.
        self._lease = lease
        self._on_cached = on_cached
        self._history_policy = history_policy or HistoryLoadPolicy()
        self._announce_lock = Lock()
        # Taken before ``_journal_capacity_lock`` wherever both are held.
        self._publication_lock = RLock()
        self._journal_capacity_lock = RLock()
        self._journal_capacity_reservations: dict[str, int] = {}
        self._journal_reservation_owner: ContextVar[str | None] = ContextVar(
            f"journal-reservation-{session_id}", default=None
        )
        self._cache_lock = RLock()
        self._cache: _CachedGeneration | None = None
        self._tail_cache: _CachedTail | None = None
        # Purely an optimization: every reuse it enables is verified against the
        # transcript being published, so a stale or empty plan costs a re-chunk
        # and never correctness.
        self._chunk_plans: dict[str, _ChunkPlan] = {}
        self._serialized_catalog: tuple[RustHarnessCapabilitySet, JsonValue] | None = (
            None
        )
        self._chunk_cache = _ChunkCache()
        self._history_index_enabled = True
        self._indexed_chunks: set[str] = set()
        self._verified_skeletons: dict[str, tuple[int, int]] = {}
        self._tail_plan: tuple[tuple[str, ...], _ChunkPlan] | None = None
        self.last_publication = ChunkPublicationStats()
        self.last_load_bytes = 0

    @property
    def exists(self) -> bool:
        _reject_symlink_components(self.root, self.session_root)
        return (self.session_root / "CURRENT").is_file()

    def delete(self) -> None:
        _reject_symlink_components(self.root, self.session_root)
        self._invalidate_cache()
        self.release_chunk_bodies()
        if not self.session_root.exists():
            return

        # Unlink CURRENT before removing the tree: on Windows, `shutil.rmtree`
        # visits `chunks/` before `CURRENT` (NTFS case-insensitive order), so a
        # partial failure (e.g. a concurrent reader or scanner holding a file
        # open) would otherwise leave `CURRENT` pointing at deleted chunks and
        # permanently break subsequent reads. Retry transient Windows sharing /
        # access-denied errors so a concurrent reader briefly holding CURRENT
        # (or another file in the tree) open does not fail deletion.
        def unlink_current() -> None:
            with suppress(FileNotFoundError):
                (self.session_root / "CURRENT").unlink()

        def remove_tree() -> None:
            try:
                shutil.rmtree(self.session_root)
            except FileNotFoundError:
                # On Python 3.12, a nested entry disappearing mid-walk raises
                # FileNotFoundError and stops rmtree with the rest of the tree
                # still on disk; only treat it as done once the root is gone.
                if self.session_root.exists():
                    raise

        if _is_windows():
            _retry_windows_transient(unlink_current)
            _retry_windows_transient(remove_tree)
        else:
            unlink_current()
            remove_tree()

    def inspect_remnant(self) -> SessionRemnantInfo:
        """Inspect a session directory whose `CURRENT` pointer is missing.

        Distinguishes a local-harness partial-delete remnant from an unrelated
        directory (such as an app-server-only folder), refuses newer-writer
        `logs/` directories, detects subagent remnants, and recovers validated
        planned child session IDs from the newest remaining generation.
        """
        _reject_symlink_components(self.root, self.session_root)
        if not self.session_root.is_dir():
            return SessionRemnantInfo(
                is_local_harness=False,
                has_logs=False,
                is_subagent=False,
                planned_children=(),
            )
        logs_root = self.session_root / _session_log.LOGS_DIRNAME
        if logs_root.exists() or logs_root.is_symlink():
            return SessionRemnantInfo(
                is_local_harness=False,
                has_logs=True,
                is_subagent=False,
                planned_children=(),
            )
        harness_markers = ("generations", "journal", "chunks")
        is_local_harness = any(
            (self.session_root / marker).exists()
            and not (self.session_root / marker).is_symlink()
            for marker in harness_markers
        )
        if not is_local_harness:
            return SessionRemnantInfo(
                is_local_harness=False,
                has_logs=False,
                is_subagent=False,
                planned_children=(),
            )
        is_subagent = False
        planned_children: tuple[str, ...] = ()
        generation_root = self.session_root / "generations"
        if generation_root.exists() or generation_root.is_symlink():
            _reject_symlink_components(self.session_root, generation_root)
            try:
                generations = sorted(
                    (
                        path
                        for path in generation_root.iterdir()
                        if _GENERATION_PATTERN.fullmatch(path.name) is not None
                        and not path.is_symlink()
                    ),
                    key=lambda path: path.name,
                    reverse=True,
                )
            except OSError:
                generations = []
            for generation_dir in generations:
                try:
                    manifest = GenerationManifestV1.model_validate(
                        json.loads(
                            _read_document_body(generation_dir / "manifest.json")
                        )
                    )
                    if manifest.session_id != self.session_id:
                        continue
                    runtime_value, _ = _read_referenced_document(
                        generation_dir, manifest.runtime_state
                    )
                except (OSError, ValueError):
                    continue
                if not isinstance(runtime_value, dict):
                    continue
                identity = runtime_value.get("identity")
                if isinstance(identity, dict) and identity.get("kind") == "subagent":
                    is_subagent = True
                lifecycle = runtime_value.get("lifecycle")
                if (
                    isinstance(lifecycle, dict)
                    and lifecycle.get("type") == "deleting_tree"
                ):
                    ordered = lifecycle.get("ordered_child_session_ids")
                    if isinstance(ordered, list):
                        child_ids = tuple(
                            child_id
                            for child_id in ordered
                            if isinstance(child_id, str)
                            and _SESSION_ID_PATTERN.fullmatch(child_id) is not None
                        )
                        if len(child_ids) == len(ordered):
                            planned_children = child_ids
                break
        return SessionRemnantInfo(
            is_local_harness=True,
            has_logs=False,
            is_subagent=is_subagent,
            planned_children=planned_children,
        )

    def release_chunk_bodies(self) -> None:
        self._chunk_cache.release()

    def write_generation(
        self,
        *,
        checkpoint: dict[str, JsonValue],
        runtime_state: RuntimeStateV3,
        projection_state: ProjectionStateV1,
        core_action_ids: frozenset[str] | None = None,
        unprojected_action_ids: frozenset[str] = frozenset(),
    ) -> GenerationManifestV1:
        _reject_symlink_components(self.root, self.session_root)
        self._refuse_log_write()
        sequence = runtime_state.snapshot_sequence
        if runtime_state.session_id != self.session_id:
            raise ValueError("runtime state belongs to another session")
        if projection_state.session_id != self.session_id:
            raise ValueError("projection state belongs to another session")
        if projection_state.snapshot_sequence != sequence:
            raise ValueError("runtime and projection snapshot sequences differ")
        if checkpoint.get("checkpoint_version") != 1:
            raise ValueError("unsupported Core checkpoint version")
        if runtime_state.quiescent:
            # The interop export is derived on read, so a checkpoint with nothing
            # to derive from would strand a fork long after the publication that
            # caused it. Checking the shape here keeps that failure at the write
            # that introduced it, without walking the transcript every turn.
            checkpoint_messages(checkpoint)
        runtime_state = _discard_provider_operation_results(runtime_state)
        runtime_state = _discard_model_inputs(runtime_state)
        if core_action_ids is not None:
            runtime_state = _release_settled_actions(
                runtime_state, core_action_ids | unprojected_action_ids
            )
            runtime_state = _release_settled_callbacks(runtime_state)

        generation_root = self.session_root / "generations"
        journal_root = self.session_root / "journal"
        _reject_symlink_components(self.session_root, generation_root)
        _reject_symlink_components(self.session_root, journal_root)
        generation = _next_generation(generation_root, sequence)
        final_dir = generation_root / generation
        # Reads keep the warm generation until the new one replaces it: under the
        # lease, a read without it is a full load from disk on the event loop.
        # Appends wait instead, so none lands in the journal this supersedes.
        with self._publication_lock:
            try:
                return self._publish_generation(
                    checkpoint=checkpoint,
                    runtime_state=runtime_state,
                    projection_state=projection_state,
                    sequence=sequence,
                    generation=generation,
                    generation_root=generation_root,
                    journal_root=journal_root,
                    final_dir=final_dir,
                )
            except BaseException:
                self._invalidate_cache()
                raise

    def _publish_generation(  # noqa: PLR0914 - one cohesive generation write
        self,
        *,
        checkpoint: dict[str, JsonValue],
        runtime_state: RuntimeStateV3,
        projection_state: ProjectionStateV1,
        sequence: int,
        generation: str,
        generation_root: Path,
        journal_root: Path,
        final_dir: Path,
    ) -> GenerationManifestV1:
        self.session_root.mkdir(
            mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True
        )
        generation_root.mkdir(mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
        journal_root.mkdir(mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
        journal_path = journal_root / f"{sequence + 1:016d}.jsonl"
        _create_empty_file(journal_path)

        chunk_root = self.session_root / _CHUNKS_DIRNAME
        _reject_symlink_components(self.session_root, chunk_root)
        chunk_root.mkdir(mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)

        saved_session_api = (
            _saved_session_api(projection_state.session_api, projection_state.snapshot)
            if projection_state.session_api is not None
            else None
        )
        staging = generation_root / f".staging-{generation}-{secrets.token_hex(8)}"
        staging.mkdir(mode=PRIVATE_DIRECTORY_MODE)
        try:
            checkpoint_envelope, checkpoint_transcript = _detach_transcript(
                checkpoint, _CHECKPOINT_MESSAGES_PATH
            )
            projection_envelope, projection_transcript = _detach_projection_history(
                projection_state
            )
            if saved_session_api is not None:
                projection_envelope["session_api"] = saved_session_api
            runtime_envelope, capability_catalog = self._detach_capability_catalog(
                runtime_state
            )
            checkpoint_plan = self._plan_transcript("checkpoint", checkpoint_transcript)
            projection_plan = self._plan_projection(projection_transcript)
            capability_plan = self._plan_transcript("capabilities", capability_catalog)
            chunk_stats = sum(
                (
                    _write_chunks(chunk_root, plan)
                    for plan in (checkpoint_plan, projection_plan, capability_plan)
                ),
                ChunkPublicationStats(),
            )
            _fsync_directory(chunk_root)
            self._index_sealed_chunks(projection_plan)

            checkpoint_record = _write_generation_record(
                staging,
                "checkpoint.json",
                checkpoint_envelope,
                checkpoint_plan.digests if checkpoint_plan is not None else None,
            )
            runtime_record = _write_generation_record(
                staging,
                "runtime-state.json",
                runtime_envelope,
                capability_plan.digests if capability_plan is not None else None,
            )
            projection_record = _write_generation_record(
                staging,
                "projection-state.json",
                projection_envelope,
                projection_plan.digests if projection_plan is not None else None,
            )
            manifest = GenerationManifestV1(
                session_id=self.session_id,
                generation=generation,
                created_at=_timestamp(),
                snapshot_sequence=sequence,
                execution_state=(
                    "quiescent" if runtime_state.quiescent else "recoverable"
                ),
                checkpoint=StoredCheckpointV1(
                    path=checkpoint_record.path,
                    sha256=checkpoint_record.sha256,
                    chunks=checkpoint_record.chunks,
                ),
                runtime_state=runtime_record,
                projection_state=projection_record,
                recovery_journal_segment=RecoveryJournalSegmentV1(
                    path=f"journal/{sequence + 1:016d}.jsonl",
                    first_sequence=sequence + 1,
                ),
            )
            # An envelope whose transcript was detached but whose descriptor names
            # no chunks reads back as a genuinely empty transcript, so a descriptor
            # rebuilt without its chunk list would lose the conversation silently.
            for descriptor, plan in (
                (manifest.checkpoint, checkpoint_plan),
                (manifest.projection_state, projection_plan),
            ):
                if (descriptor.chunks is None) != (plan is None):
                    raise ValueError("a detached transcript is missing its chunk list")
            manifest_bytes = _write_document(
                staging / "manifest.json",
                manifest.model_dump(mode="json", by_alias=True),
            )
            _fsync_directory(staging)
            _durable_replace(staging, final_dir)
            _fsync_directory(generation_root)
            written_minor = (
                _GZIP_CHUNKS_MINOR
                if chunk_stats.reused_compressed_only
                else STORE_FORMAT_MINOR
            )
            current = CurrentPointerV1(
                session_id=self.session_id,
                store_format_minor=written_minor,
                generation=generation,
                snapshot_sequence=sequence,
                manifest_sha256=_sha256(manifest_bytes),
            )
            current_bytes = _replace_document(
                self.session_root / "CURRENT",
                current.model_dump(mode="json", by_alias=True),
            )
        except BaseException:
            if staging.exists():
                for child in staging.iterdir():
                    child.unlink()
                staging.rmdir()
            raise
        # Only now that the manifest naming them is durable: a plan recorded
        # ahead of the commit could let the next publication reuse a chunk this
        # one never published.
        for key, plan in (
            ("checkpoint", checkpoint_plan),
            ("projection", projection_plan),
            ("capabilities", capability_plan),
        ):
            if plan is not None:
                self._chunk_plans[key] = _without_bodies(plan)
        if self._tail_plan is not None:
            self._tail_plan = (self._tail_plan[0], _without_bodies(self._tail_plan[1]))
        self.last_publication = chunk_stats
        self._prime_cache(
            manifest=manifest,
            checkpoint=checkpoint,
            runtime_state=runtime_state,
            # What a load reads back, so a warm read matches a reopen.
            projection_state=(
                projection_state
                if saved_session_api is None
                else projection_state.model_copy(
                    update={
                        "session_api": _loaded_session_api(
                            saved_session_api, projection_state.snapshot, set()
                        )
                    }
                )
            ),
            generation_dir=final_dir,
            manifest_sha256=current.manifest_sha256,
            current=current_bytes,
            journal_path=journal_path,
            store_format_minor=written_minor,
        )
        # After priming: a held lazy generation still names the chunks this sweeps.
        _discard_superseded(generation_root, journal_root)
        if chunk_stats.sealed:
            # Sweeping every publication would cost the pool's size per turn.
            # Sealing happens once per chunk of transcript growth, and between
            # sweeps the garbage is one superseded open tail per publication.
            _collect_chunks(
                self.session_root,
                generation_root,
                skeletons=self._history_index_enabled,
            )
        return manifest

    def _detach_capability_catalog(
        self, runtime_state: RuntimeStateV3
    ) -> tuple[dict[str, JsonValue], list[JsonValue] | None]:
        """The runtime document's envelope and its capability catalog, serialized.

        The catalog travels to the chunk pool as a one-item list; a Session with
        no catalog detaches nothing. The serialization is reused for as long as
        the Runtime passes the same catalog object, so a published catalog must
        never be mutated in place: reconfiguration replaces it.
        """
        envelope = cast(
            dict[str, JsonValue],
            runtime_state.model_dump(
                mode="json", by_alias=True, exclude={_CAPABILITY_CATALOG_KEY}
            ),
        )
        envelope[_CAPABILITY_CATALOG_KEY] = None
        catalog = runtime_state.core_capabilities
        if catalog is None:
            return envelope, None
        return envelope, [self._serialize_catalog(catalog)]

    def _serialize_catalog(self, catalog: RustHarnessCapabilitySet) -> JsonValue:
        serialized = self._serialized_catalog
        if serialized is None or serialized[0] is not catalog:
            serialized = (
                catalog,
                cast(JsonValue, catalog.model_dump(mode="json", by_alias=True)),
            )
            self._serialized_catalog = serialized
        return serialized[1]

    def _plan_projection(self, history: list[JsonValue] | HistoryEntries) -> _ChunkPlan:
        """Chunk the history, keeping a lazily loaded prefix as the chunks it is."""
        if not isinstance(history, HistoryEntries) or not history.prefix:
            plan = self._plan_transcript(
                "projection", cast(list[JsonValue], list(history))
            )
            assert plan is not None
            return plan
        prefix = history.prefix
        digests = tuple(chunk.sha256 for chunk in prefix)
        previous = self._tail_plan
        tail_plan = _plan_chunks(
            cast(list[JsonValue], history.tail),
            previous[1] if previous is not None and previous[0] == digests else None,
        )
        self._tail_plan = (digests, tail_plan)
        return _ChunkPlan(
            chunks=tuple(
                _Chunk(
                    items=[], sha256=chunk.sha256, sealed=True, body=None, stored=chunk
                )
                for chunk in prefix
            )
            + tail_plan.chunks
        )

    def _index_sealed_chunks(self, plan: _ChunkPlan | None) -> None:
        """Save the skeleton of each sealed history chunk that has none yet."""
        if plan is None or not self._history_index_enabled:
            return
        index_root = self.session_root / _HISTORY_INDEX_DIRNAME
        for chunk in plan.chunks:
            if not chunk.sealed or chunk.sha256 in self._indexed_chunks:
                continue
            skeleton = (
                chunk.stored.skeleton
                if chunk.stored is not None
                else tuple(
                    entry_skeleton(cast(JsonObject, item)) for item in chunk.items
                )
            )
            try:
                _write_chunk_skeleton(index_root, chunk.sha256, skeleton)
            except OSError:
                # The index only saves reads; a later publication retries.
                logger.debug("History index chunk write failed", exc_info=True)
                continue
            self._indexed_chunks.add(chunk.sha256)

    def _history_split(
        self,
        generation_dir: Path,
        manifest: GenerationManifestV1,
        read: _ReadBytes,
        *,
        journal_empty: bool | None = None,
        verify_index: bool = False,
    ) -> tuple[tuple[StoredHistoryChunk, ...], tuple[str, ...]] | None:
        """The leading history chunks a load can leave on disk, and the rest.

        Only when none of the recovery journal's records needs the whole history
        (a full snapshot, or a delta that sets every entry), so the folded history
        is the published one. A sealed chunk without a skeleton is indexed by streaming it, so a
        store no build with the index has written opens lazily too. While a journal
        is to be replayed, every skeleton is checked against its chunk first: the
        replay finds entries by them. At least the
        history policy's ``loaded_tail_entries`` newest entries stay to be read.
        """
        digests = manifest.projection_state.chunks
        if not self._history_index_enabled or not digests:
            return None
        if journal_empty is None:
            journal_path = self.session_root / manifest.recovery_journal_segment.path
            _reject_symlink_components(self.session_root, journal_path)
            if os.lstat(journal_path).st_size:
                needs_whole, verify_index = _scan_journal(
                    journal_path,
                    _TAIL_UNSAFE_MARKERS,
                    _ID_EDIT_MARKERS,
                    first_decides=True,
                )
                journal_empty = not needs_whole
            else:
                journal_empty = True
        if not journal_empty:
            return None
        index_root = self.session_root / _HISTORY_INDEX_DIRNAME
        skeletons: list[tuple[EntrySkeleton, ...]] = []
        # The newest chunk is the open one, which has no skeleton.
        for digest in digests[:-1]:
            loaded = (
                None if verify_index else _read_chunk_skeleton(index_root, digest)
            ) or self._index_chunk_streaming(digest, verify=verify_index)
            if loaded is None:
                break
            skeleton, size = loaded
            read.count += size
            skeletons.append(skeleton)
        if not skeletons:
            return None
        tail_entries = 0
        while skeletons and tail_entries < self._history_policy.loaded_tail_entries:
            tail_entries += len(skeletons.pop())
        if not skeletons:
            return None
        reader = self._stored_chunk_reader()

        def on_mismatch(digest: str) -> None:
            with suppress(OSError):
                (index_root / f"{digest}.json").unlink()
            self._indexed_chunks.discard(digest)
            self._verified_skeletons.pop(digest, None)
            raise HarnessInvalidSessionStoreError(
                self.session_id,
                "Older session history does not match its index; reopen the session",
            )

        prefix = tuple(
            StoredHistoryChunk(
                sha256=digest, skeleton=skeleton, reader=reader, on_mismatch=on_mismatch
            )
            for digest, skeleton in zip(digests, skeletons, strict=False)
        )
        self._indexed_chunks.update(chunk.sha256 for chunk in prefix)
        return prefix, digests[len(prefix) :]

    def _index_chunk_streaming(
        self, digest: str, *, verify: bool = False
    ) -> tuple[tuple[EntrySkeleton, ...], int] | None:
        """Index one sealed history chunk that has no skeleton yet, keeping none of
        its items: one chunk is decoded at a time. With ``verify``, a saved
        skeleton that is not the chunk's is replaced, once per store: a chunk is
        immutable, so a skeleton file this store checked is read as it is until
        the file changes.
        """
        index_root = self.session_root / _HISTORY_INDEX_DIRNAME
        if verify and (checked := self._verified_skeletons.get(digest)) is not None:
            if (
                _file_signature(index_root / f"{digest}.json") == checked
                and (saved := _read_chunk_skeleton(index_root, digest)) is not None
            ):
                return saved
        try:
            body = _read_pooled_chunk(self.session_root / _CHUNKS_DIRNAME, digest)
            if _sha256(body) != digest or not _is_sealed_chunk_body(body):
                return None
            items = json.loads(body)
        except (OSError, ValueError):
            return None
        if not isinstance(items, list) or not all(
            isinstance(item, dict) for item in items
        ):
            return None
        skeleton = tuple(entry_skeleton(cast(JsonObject, item)) for item in items)
        path = index_root / f"{digest}.json"
        saved = _read_chunk_skeleton(index_root, digest) if verify else None
        if saved is None or saved[0] != skeleton:
            if saved is not None or _is_garbage(path):
                with suppress(OSError):
                    path.unlink()
            self._save_skeleton(digest, skeleton)
        if verify and (signature := _file_signature(path)) is not None:
            self._verified_skeletons[digest] = signature
        return skeleton, len(body)

    def _unread_names(self, digests: tuple[str, ...]) -> set[str] | None:
        """The entry ids of the chunks a tail read left on disk, or None when that
        cannot be told. Each chunk is decoded alone and checked against its saved
        skeleton, so the pass holds no more than one chunk and trusts no skeleton.
        """
        names: set[str] = set()
        for digest in digests:
            saved = self._index_chunk_streaming(digest, verify=True)
            if saved is None:
                return None
            names.update(row[0] for row in saved[0] if row[0] is not None)
        return names

    def _unread_names_any(self, digests: tuple[str, ...], ids: set[str]) -> bool:
        names = self._unread_names(digests)
        return names is None or not names.isdisjoint(ids)

    def _unread_names_checker(
        self, digests: tuple[str, ...]
    ) -> Callable[[set[str]], bool]:
        """``_unread_names_any`` for one tail read: the chunks are walked once, on
        the first record that asks, however many records ask.
        """
        walked: list[set[str] | None] = []

        def names_any(ids: set[str]) -> bool:
            if not walked:
                walked.append(self._unread_names(digests))
            names = walked[0]
            return names is None or not names.isdisjoint(ids)

        return names_any

    def _save_skeleton(self, digest: str, skeleton: tuple[EntrySkeleton, ...]) -> None:
        try:
            _write_chunk_skeleton(
                self.session_root / _HISTORY_INDEX_DIRNAME, digest, skeleton
            )
        except (OSError, ValueError):
            logger.debug("History index chunk write failed", exc_info=True)
            return
        self._indexed_chunks.add(digest)

    def _index_read_chunk(
        self, digest: str, body: bytes, items: list[JsonValue]
    ) -> None:
        """Save the skeleton of a sealed history chunk a load read whole.

        A session no build with the index has written gets one as it is read,
        so its next load can leave its older history on disk.
        """
        if (
            not self._history_index_enabled
            or digest in self._indexed_chunks
            or not _is_sealed_chunk_body(body)
        ):
            return
        self._save_skeleton(
            digest, tuple(entry_skeleton(cast(JsonObject, item)) for item in items)
        )

    def _stored_chunk_reader(self) -> Callable[[str], list[JsonObject]]:
        chunk_root = self.session_root / _CHUNKS_DIRNAME

        def read_chunk(digest: str) -> list[JsonObject]:
            try:
                with self._cache_lock:
                    body = self._chunk_cache.read(chunk_root, digest)
            except FileNotFoundError as exc:
                # A later generation no longer names the chunk: this history is
                # stale, and only a new load can answer.
                raise HarnessInvalidSessionStoreError(
                    self.session_id,
                    "Older session history changed since it was loaded; reopen the session",
                ) from exc
            _log_disk_read(self.session_id, "chunk", len(body))
            items = json.loads(body)
            if not isinstance(items, list) or not all(
                isinstance(item, dict) for item in items
            ):
                raise ValueError(f"stored chunk is not a history run: {digest}")
            return cast(list[JsonObject], items)

        return read_chunk

    def load_full_for_runtime(self) -> StoredSession:
        """``load``, with every history entry read into memory.

        For the few callers that must hand the whole history to code that
        cannot take it lazily; every other caller uses ``load``.
        ``test_vibe_resume_cost`` lists the callers allowed here.
        """
        stored = self.load()
        entries = stored.projection_state.snapshot.history.entries
        if not isinstance(entries, HistoryEntries):
            return stored
        return stored.with_history(entries.materialized())

    def _plan_transcript(
        self, key: str, transcript: list[JsonValue] | None
    ) -> _ChunkPlan | None:
        if transcript is None:
            return None
        return _plan_chunks(transcript, self._chunk_plans.get(key))

    def load(self) -> StoredSession:
        held = self.held_session_unlocked()
        if held is not None:
            return held
        try:
            with self._cache_lock:
                cached = self._valid_cached_session()
                if cached is not None:
                    return cached
                self._cache = None
                self._tail_cache = None
                session, key, loaded_bytes = self._load_current()
                self._cache = _CachedGeneration(key=key, session=session)
                self.last_load_bytes = loaded_bytes
                return session
        except HarnessInvalidSessionStoreError:
            raise
        except Exception as exc:
            raise HarnessInvalidSessionStoreError(
                self.session_id, f"Invalid Unified session store: {exc}"
            ) from exc

    def held_session_unlocked(self) -> StoredSession | None:
        """The cached load while the lease is held, else None; ``load``'s
        answer without taking its lock, for reads on every request. Safe
        without the lock: ``_cache`` is only ever replaced whole, and while the
        lease is held ``load`` returns that same object. Use ``held_generation``
        where the load and its on-disk identity must be read together.
        """
        cached = self._cache
        if cached is None or not self._lease_held():
            return None
        return cached.session

    def held_generation(self) -> HeldGeneration | None:
        """The cached load, without reading the filesystem: while the lease is
        held nothing else writes the store. Load and identity are read under one
        lock, so a record on disk but not yet folded in is never claimed.
        """
        with self._cache_lock:
            cached = self._cache
            if cached is None or not self._lease_held():
                return None
            key = cached.key
            return HeldGeneration(
                session=cached.session,
                current_sha256=hashlib.sha256(
                    key.current.removesuffix(b"\n")
                ).hexdigest(),
                journal_path=key.journal_path.relative_to(self.session_root).as_posix(),
                journal_size=key.journal_size,
                journal_mtime_ns=key.journal_mtime_ns,
            )

    def _lease_held(self) -> bool:
        return self._lease is not None and self._lease.held

    def _valid_cached_session(self) -> StoredSession | None:
        cached = self._cache
        if cached is not None and (
            self._lease_held()
            or self._read_cache_key(cached.key.journal_path) == cached.key
        ):
            return cached.session
        return None

    def read_projection_tail(self, entries: int) -> ProjectionTail | None:
        """Read the newest ``entries`` history entries without loading the session.

        Reads the pointer, the manifest, the projection and Runtime state
        envelopes, and only the trailing projection history chunks the page
        needs; never the checkpoint or any other chunk. Returns None whenever
        only ``load`` can answer: the recovery journal holds records to replay,
        or the store is one this read cannot vouch for, which ``load`` reports.
        """
        try:
            with self._cache_lock:
                cached = self._valid_cached_session()
                if cached is not None:
                    return _projection_tail(
                        cached.projection_state,
                        cached.projection_state.snapshot.history.entries,
                        entries,
                        cached.runtime_state.session_metadata,
                        is_log=cached.is_log,
                        subagents=cached.runtime_state.subagents,
                    )
                tail = self._tail_cache
                if (
                    tail is not None
                    and tail.entries >= entries
                    and self._read_cache_key(tail.key.journal_path) == tail.key
                ):
                    return _narrowed_tail(tail.tail, entries)
                self._cache = None
                self._tail_cache = None
                read = self._read_projection_tail(entries)
                if read is None:
                    return None
                self._tail_cache, loaded_bytes = read
                self.last_load_bytes = loaded_bytes
                return self._tail_cache.tail
        except Exception:
            logger.debug("Projection tail read fell back to a full load", exc_info=True)
            return None

    def fold_journal(self) -> bool:
        """Publish the session's effective state as a generation, so the next open
        replays no journal. False when there is none to fold, the session is not
        at rest, or the journal holds more than projection records: a Runtime
        folds those with a Core checkpoint of its own.
        """
        stored = self.load()
        if not stored.journal or not stored.runtime_state.quiescent:
            return False
        if not all(
            isinstance(record, ProjectionDeltaRecordV1 | SessionRelocatedRecordV1)
            for record in stored.journal
        ):
            # A Core input is replayed onto the checkpoint: only a Runtime that
            # holds the Core can publish a checkpoint that already has it.
            return False
        sequence = stored.runtime_state.snapshot_sequence
        self.write_generation(
            checkpoint=stored.checkpoint,
            runtime_state=stored.runtime_state,
            projection_state=stored.projection_state.model_copy(
                update={"snapshot_sequence": sequence}
            ),
        )
        return True

    def _read_projection_tail(self, entries: int) -> tuple[_CachedTail, int] | None:
        read = _ReadBytes()
        try:
            tail = self._read_tail_documents(entries, read)
        except BaseException as exc:
            _log_disk_read(self.session_id, "tail", read.count, exc)
            raise
        if tail is None:
            _log_disk_read(self.session_id, "tail", read.count, "declined")
            return None
        _log_disk_read(self.session_id, "tail", tail[1])
        return tail

    def _read_tail_documents(  # noqa: PLR0912, PLR0914, PLR0915 - one cohesive partial load
        self, entries: int, read: _ReadBytes
    ) -> tuple[_CachedTail, int] | None:
        _reject_symlink_components(self.root, self.session_root)
        current_value, current_canonical = _read_document_bytes(
            self.session_root / "CURRENT"
        )
        newer_minor = CurrentPointerV1.newer_minor(current_value)
        if newer_minor is not None:
            raise HarnessStoreRequiresNewerReaderError(self.session_id, newer_minor)
        if LogPointerV1.describes(current_value):
            return None
        current = CurrentPointerV1.model_validate(current_value)
        if current.session_id != self.session_id:
            raise ValueError("CURRENT names another session")
        generation_dir = self.session_root / "generations" / current.generation
        _reject_symlink_components(self.session_root, generation_dir)
        manifest_value, manifest_bytes = _read_document_bytes(
            generation_dir / "manifest.json"
        )
        if _sha256(manifest_bytes) != current.manifest_sha256:
            raise ValueError("manifest digest mismatch")
        manifest = GenerationManifestV1.model_validate(manifest_value)
        if (
            manifest.session_id != self.session_id
            or manifest.generation != current.generation
            or manifest.snapshot_sequence != current.snapshot_sequence
        ):
            raise ValueError("CURRENT and manifest disagree")

        journal_path = self.session_root / manifest.recovery_journal_segment.path
        _reject_symlink_components(self.session_root, journal_path)
        journal_stat = os.lstat(journal_path)
        if not S_ISREG(journal_stat.st_mode):
            raise ValueError("recovery journal must be a regular file")
        journal = (
            _read_projection_journal(
                journal_path, manifest.recovery_journal_segment.first_sequence
            )
            if journal_stat.st_size
            else ()
        )
        if journal is None:
            return None
        read.count += journal_stat.st_size

        runtime_value, runtime_bytes = _read_referenced_document(
            generation_dir, manifest.runtime_state
        )
        read.count += runtime_bytes
        if not isinstance(runtime_value, dict):
            raise ValueError("runtime state must be an object")
        if runtime_value.get("runtime_state_version") != _RUNTIME_STATE_VERSION:
            raise ValueError("unsupported Runtime state version")
        if runtime_value.get("session_id") != self.session_id:
            raise ValueError("runtime state belongs to another session")
        if runtime_value.get("snapshot_sequence") != manifest.snapshot_sequence:
            raise ValueError("runtime state sequence does not match manifest")
        session_metadata = SessionMetadataV1.model_validate(
            runtime_value.get("session_metadata")
        )
        subagents = _tail_subagents(runtime_value.get("subagents"))

        projection_value, document_bytes = _read_referenced_document(
            generation_dir, manifest.projection_state
        )
        read.count += document_bytes
        unread: tuple[str, ...] = ()
        if manifest.projection_state.chunks is not None:
            # One entry past the page names the cursor of the history before it.
            history, chunk_bytes, chunks_read = _read_trailing_chunks(
                self.session_root / _CHUNKS_DIRNAME,
                manifest.projection_state.chunks,
                entries + 1,
                self._chunk_cache,
            )
            unread = manifest.projection_state.chunks[
                : len(manifest.projection_state.chunks) - chunks_read
            ]
            _attach_transcript(projection_value, _PROJECTION_HISTORY_PATH, history)
            read.count += chunk_bytes
        if isinstance(projection_value, dict):
            # The tail carries no Session API facts (``_projection_tail``): they
            # are read against the whole saved history, which a tail lacks.
            projection_value.pop("session_api", None)
        projection = ProjectionStateV1.model_validate(projection_value)
        if projection.session_id != self.session_id:
            raise ValueError("projection state belongs to another session")
        if projection.snapshot_sequence != manifest.snapshot_sequence:
            raise ValueError("projection state sequence does not match manifest")
        key = _GenerationCacheKey(
            current=current_canonical + b"\n",
            journal_path=journal_path,
            journal_size=journal_stat.st_size,
            journal_mtime_ns=journal_stat.st_mtime_ns,
        )
        advanced = _advance_tail(
            projection,
            session_metadata,
            journal,
            entries,
            self._unread_names_checker(unread) if unread else None,
        )
        if advanced is None:
            return None
        projection, session_metadata = advanced
        tail = _projection_tail(
            projection,
            projection.snapshot.history.entries,
            entries,
            session_metadata,
            subagents=subagents,
        )
        return _CachedTail(key=key, entries=entries, tail=tail), read.count

    def _load_current(self) -> tuple[StoredSession, _GenerationCacheKey, int]:
        pointer = self._current_bytes()
        try:
            return self._load()
        except Exception:
            # Only a moved pointer can mean a collection took the generation out
            # from under this read; anything else is a genuinely broken store.
            if pointer is None or self._current_bytes() == pointer:
                raise
            return self._load()

    def _current_bytes(self) -> bytes | None:
        try:
            return (self.session_root / "CURRENT").read_bytes()
        except OSError:
            return None

    def _invalidate_cache(self) -> None:
        with self._cache_lock:
            self._cache = None
            self._tail_cache = None
            self.last_load_bytes = 0

    def adopt_cached_generation(self, source: UnifiedSessionStore) -> None:
        if source is self or source.session_root != self.session_root:
            return
        with source._cache_lock:
            cached = source._cache
        if cached is None:
            return
        with self._cache_lock:
            if self._cache is not None:
                return
            if self._read_cache_key(cached.key.journal_path) == cached.key:
                self._cache = cached
                self.last_load_bytes = source.last_load_bytes

    def _prime_cache(
        self,
        *,
        manifest: GenerationManifestV1,
        checkpoint: dict[str, JsonValue],
        runtime_state: RuntimeStateV3,
        projection_state: ProjectionStateV1,
        generation_dir: Path,
        manifest_sha256: str,
        current: bytes,
        journal_path: Path,
        store_format_minor: int,
    ) -> None:
        # Reading the documents back to digest them keeps what the post-publication
        # `load` did for the writer -- proving the bytes landed -- without the parse.
        try:
            _verify_published_documents(generation_dir, manifest, manifest_sha256)
            # `load` returns what it read through `_apply_journal`, which sorts every
            # collection. A caller that hands over an unsorted state gets bytes no
            # reader would accept, so leave it to the load to say so.
            settled = _apply_journal(runtime_state, projection_state, ()) == (
                runtime_state,
                projection_state,
            )
            key = self._read_cache_key(journal_path)
        except (OSError, ValueError):
            # Anything found here, `load` finds too, and reports it the usual way.
            self._invalidate_cache()
            return
        if (
            not settled
            or key is None
            or key.current != current
            or key.journal_size != 0
        ):
            self._invalidate_cache()
            return
        with self._cache_lock:
            self._tail_cache = None
            self._cache = _CachedGeneration(
                key=key,
                session=StoredSession(
                    manifest=manifest,
                    checkpoint=checkpoint,
                    runtime_state=runtime_state,
                    projection_state=projection_state,
                    journal=(),
                    store_format_minor=store_format_minor,
                    published_runtime_state=runtime_state,
                    published_projection_state=projection_state,
                ),
            )
        self._announce_cached()

    def _announce_cached(self) -> None:
        if self._on_cached is None:
            return
        # Read under the lock that orders announcements, so the last one
        # always carries the newest cached generation.
        with self._announce_lock:
            held = self.held_generation()
            if held is not None:
                self._on_cached(held)

    def _read_cache_key(self, journal_path: Path) -> _GenerationCacheKey | None:
        # A hit skips the checks a full load runs, so a store directory swapped for a
        # link after the cache was filled would otherwise go unnoticed.
        self._reject_linked_store(journal_path)
        try:
            current = (self.session_root / "CURRENT").read_bytes()
            # lstat so a journal swapped for a symlink misses the cache and is
            # rejected by the full load rather than silently trusted.
            stat = os.lstat(journal_path)
        except OSError:
            return None
        return _GenerationCacheKey(
            current=current,
            journal_path=journal_path,
            journal_size=stat.st_size,
            journal_mtime_ns=stat.st_mtime_ns,
            log_names=(
                self._log_names()
                if journal_path.parent.name == _session_log.LOGS_DIRNAME
                else ()
            ),
        )

    def _log_names(self) -> tuple[str, ...]:
        return tuple(log.path.name for log in _session_log.log_files(self.session_root))

    def _reject_linked_store(self, journal_path: Path) -> None:
        _reject_symlink_components(self.root, self.session_root)
        _reject_symlink(self.session_root / "generations")
        _reject_symlink_components(self.session_root, journal_path)

    def _load(self) -> tuple[StoredSession, _GenerationCacheKey, int]:
        read = _ReadBytes()
        try:
            loaded = self._read_generation(read)
        except BaseException as exc:
            _log_disk_read(
                self.session_id, "lazy" if read.lazy else "full", read.count, exc
            )
            raise
        _log_disk_read(self.session_id, "lazy" if read.lazy else "full", loaded[2])
        return loaded

    def _read_generation(  # noqa: PLR0914 - one cohesive generation load
        self, read: _ReadBytes
    ) -> tuple[StoredSession, _GenerationCacheKey, int]:
        _reject_symlink_components(self.root, self.session_root)
        current_path = self.session_root / "CURRENT"
        current_value, current_canonical = _read_document_bytes(current_path)
        newer_minor = CurrentPointerV1.newer_minor(current_value)
        if newer_minor is not None:
            raise HarnessStoreRequiresNewerReaderError(self.session_id, newer_minor)
        if LogPointerV1.describes(current_value):
            return self._read_log(read, current_value, current_canonical)
        current = CurrentPointerV1.model_validate(current_value)
        if current.session_id != self.session_id:
            raise ValueError("CURRENT names another session")
        generation_dir = self.session_root / "generations" / current.generation
        _reject_symlink_components(self.session_root, generation_dir)
        manifest_path = generation_dir / "manifest.json"
        manifest_value, manifest_bytes = _read_document_bytes(manifest_path)
        if _sha256(manifest_bytes) != current.manifest_sha256:
            raise ValueError("manifest digest mismatch")
        manifest = GenerationManifestV1.model_validate(manifest_value)
        if (
            manifest.session_id != self.session_id
            or manifest.generation != current.generation
            or manifest.snapshot_sequence != current.snapshot_sequence
        ):
            raise ValueError("CURRENT and manifest disagree")

        checkpoint, runtime_state, projection_state, unreadable_sparse_history = (
            self._read_published(generation_dir, manifest, read)
        )

        journal_path = self.session_root / manifest.recovery_journal_segment.path
        _reject_symlink_components(self.session_root, journal_path)
        # Sample the journal before reading it: a concurrent append then makes the
        # key look stale and forces a reload, whereas sampling afterwards could
        # record a size that already covers records this load never saw.
        journal_stat = os.lstat(journal_path)
        journal = _read_journal(
            journal_path,
            manifest.recovery_journal_segment.first_sequence,
            unreadable_sparse_history,
        )
        _warn_unreadable_sparse_positions(self.session_id, unreadable_sparse_history)
        effective_runtime, effective_projection = _apply_journal(
            runtime_state, projection_state, journal
        )
        session = StoredSession(
            manifest=manifest,
            checkpoint=checkpoint,
            runtime_state=effective_runtime,
            projection_state=effective_projection,
            journal=journal,
            store_format_minor=current.store_format_minor,
            published_runtime_state=runtime_state,
            published_projection_state=projection_state,
        )
        key = _GenerationCacheKey(
            current=current_canonical + b"\n",
            journal_path=journal_path,
            journal_size=journal_stat.st_size,
            journal_mtime_ns=journal_stat.st_mtime_ns,
        )
        read.count += journal_stat.st_size
        return session, key, read.count

    def _read_published(  # noqa: PLR0914 - one cohesive document load
        self,
        generation_dir: Path,
        manifest: GenerationManifestV1,
        read: _ReadBytes,
        *,
        journal_empty: bool | None = None,
        verify_index: bool = False,
    ) -> tuple[dict[str, JsonValue], RuntimeStateV3, ProjectionStateV1, set[str]]:
        chunk_root = self.session_root / _CHUNKS_DIRNAME
        checkpoint_value, read.count = _read_referenced_document(
            generation_dir, manifest.checkpoint
        )
        checkpoint = cast(dict[str, JsonValue], checkpoint_value)
        if (
            checkpoint.get("checkpoint_version")
            != manifest.checkpoint.checkpoint_version
        ):
            raise ValueError("Core checkpoint version mismatch")
        if manifest.checkpoint.chunks is not None:
            messages, chunk_bytes = _read_chunked_transcript(
                chunk_root, manifest.checkpoint.chunks, self._chunk_cache
            )
            _attach_transcript(checkpoint, _CHECKPOINT_MESSAGES_PATH, messages)
            read.count += chunk_bytes
        runtime_state_value, document_bytes = _read_referenced_document(
            generation_dir, manifest.runtime_state
        )
        read.count += document_bytes
        if manifest.runtime_state.chunks is not None:
            catalog, chunk_bytes = _read_chunked_transcript(
                chunk_root, manifest.runtime_state.chunks, self._chunk_cache
            )
            _attach_pooled_value(runtime_state_value, _CAPABILITY_CATALOG_KEY, catalog)
            read.count += chunk_bytes
        projection_value, document_bytes = _read_referenced_document(
            generation_dir, manifest.projection_state
        )
        read.count += document_bytes
        stored_prefix: tuple[StoredHistoryChunk, ...] = ()
        if manifest.projection_state.chunks is not None:
            split = self._history_split(
                generation_dir,
                manifest,
                read,
                journal_empty=journal_empty,
                verify_index=verify_index,
            )
            if split is not None:
                stored_prefix, tail_digests = split
                read.lazy = True
            else:
                tail_digests = manifest.projection_state.chunks
            history, chunk_bytes = _read_chunked_transcript(
                chunk_root, tail_digests, self._chunk_cache, self._index_read_chunk
            )
            _attach_transcript(projection_value, _PROJECTION_HISTORY_PATH, history)
            read.count += chunk_bytes
        # One warning per load, however many records dropped their positions.
        unreadable_sparse_history: set[str] = set()
        projection_state = _validated_projection(
            projection_value, stored_prefix, unreadable_sparse_history
        )
        runtime_state = _load_runtime_state(runtime_state_value, projection_state)
        # No read of interop-export.json: a generation written before minor 3 still
        # carries one, and `StoredSession.interop_export` derives the same value from
        # the checkpoint it was written from.
        if runtime_state.session_id != self.session_id:
            raise ValueError("runtime state belongs to another session")
        if projection_state.session_id != self.session_id:
            raise ValueError("projection state belongs to another session")
        if runtime_state.snapshot_sequence != manifest.snapshot_sequence:
            raise ValueError("runtime state sequence does not match manifest")
        if projection_state.snapshot_sequence != manifest.snapshot_sequence:
            raise ValueError("projection state sequence does not match manifest")
        if runtime_state.quiescent != (manifest.execution_state == "quiescent"):
            raise ValueError("execution state does not match Runtime recovery state")

        return checkpoint, runtime_state, projection_state, unreadable_sparse_history

    def _read_log(
        self, read: _ReadBytes, current_value: JsonValue, current_canonical: bytes
    ) -> tuple[StoredSession, _GenerationCacheKey, int]:
        """Load the newest log's newest checkpoint and replay the records after it.

        A writer puts a checkpoint's documents and chunks on disk before its
        line, and publishes a log only once its first checkpoint is there, so
        anything missing is damage, as a missing record is.
        """
        pointer = LogPointerV1.model_validate(current_value)
        if pointer.session_id != self.session_id:
            raise ValueError("CURRENT names another session")
        logs = _session_log.log_files(self.session_root)
        if not logs:
            raise ValueError("session log is missing")
        log = logs[-1]
        session, log_stat, log_bytes = self._read_log_file(log.path, read, pointer)
        key = _GenerationCacheKey(
            current=current_canonical + b"\n",
            journal_path=log.path,
            journal_size=log_stat.st_size,
            journal_mtime_ns=log_stat.st_mtime_ns,
            log_names=tuple(file.path.name for file in logs),
        )
        read.count += log_bytes
        return session, key, read.count

    def _read_log_file(  # noqa: PLR0914 - one cohesive log load
        self, path: Path, read: _ReadBytes, pointer: LogPointerV1
    ) -> tuple[StoredSession, os.stat_result, int]:
        _reject_symlink_components(self.session_root, path)
        # Sampled first, as a journal is: an append in between only makes the
        # cached load look stale.
        log_stat = os.lstat(path)
        end = _session_log.committed_length(path)
        log_bytes = 0
        unreadable_sparse_history: set[str] = set()
        suffix: list[JournalRecordV1] = []
        newer_sequence: int | None = None
        for line in _session_log.reverse_lines(path, end):
            log_bytes += len(line.data) + 1
            record = self._parse_log_record(
                line, pointer.store_format_minor, unreadable_sparse_history
            )
            if record is None:
                continue
            if newer_sequence is not None and record.sequence != newer_sequence - 1:
                raise ValueError("session log sequence gap")
            newer_sequence = record.sequence
            if isinstance(record, LogHeaderRecordV1):
                raise ValueError("session log has no checkpoint")
            if isinstance(record, LogCheckpointRecordV1):
                manifest = _log_checkpoint_manifest(self.session_id, record)
                checkpoint, runtime_state, projection_state, unreadable = (
                    self._read_published(
                        self.session_root / _DOCUMENTS_DIRNAME,
                        manifest,
                        read,
                        # Replay of the records after it works on a lazy history.
                        journal_empty=True,
                        verify_index=_edits_entries_by_id(suffix),
                    )
                )
                break
            if record.type in _PAYLOAD_TYPES:
                suffix.append(cast(JournalRecordV1, record))
        else:
            raise ValueError("session log has no checkpoint")
        unreadable_sparse_history |= unreadable
        _warn_unreadable_sparse_positions(self.session_id, unreadable_sparse_history)
        journal = tuple(reversed(suffix))
        effective_runtime, effective_projection = _apply_journal(
            runtime_state, projection_state, journal
        )
        session = StoredSession(
            manifest=manifest,
            checkpoint=checkpoint,
            runtime_state=effective_runtime,
            projection_state=effective_projection,
            journal=journal,
            store_format_minor=pointer.store_format_minor,
            published_runtime_state=runtime_state,
            published_projection_state=projection_state,
            is_log=True,
        )
        return session, log_stat, log_bytes

    def _parse_log_record(
        self,
        line: _session_log.LogLine,
        minor: int,
        unreadable_sparse_history: set[str],
    ) -> _LogRecord | None:
        raw = line.data
        # A line without its own digest is a torn write a later writer ended:
        # never a committed record. A record lost in between shows as a
        # sequence gap; only the newest record can be lost unseen.
        if _journal_record_digest(raw) is None:
            logger.warning(
                "Unified session log skipped an unreadable line",
                extra={"session_id": self.session_id, "offset": line.offset},
            )
            return None
        try:
            return _LOG_RECORD_ADAPTER.validate_json(
                raw, context={_UNREADABLE_SPARSE_HISTORY_KEY: unreadable_sparse_history}
            )
        except ValidationError as exc:
            value = json.loads(raw)
            record_type = value.get("type") if isinstance(value, dict) else None
            if isinstance(record_type, str) and record_type not in _LOG_RECORD_TYPES:
                raise HarnessStoreRequiresNewerReaderError(
                    self.session_id, minor
                ) from exc
            raise ValueError(f"invalid session log record at {line.offset}") from exc

    @property
    def is_log(self) -> bool:
        """Whether a newer build keeps this session as a log."""
        try:
            current = json.loads((self.session_root / "CURRENT").read_bytes())
        except (OSError, ValueError):
            return False
        return LogPointerV1.describes(current)

    def _refuse_log_write(self, stored: StoredSession | None = None) -> None:
        # A writer starts or migrates a log only while it holds the session's
        # lease, so while this store holds it the held load decides; without
        # either, the pointer on disk does, since a cached load can predate
        # that change.
        if stored is None:
            stored = self.held_session_unlocked()
        is_log = stored.is_log if stored is not None else self.is_log
        if is_log:
            raise HarnessStoreRequiresNewerWriterError(self.session_id)

    def repair_diverged_generation(
        self, config: RustHarnessConfig, sequence: int
    ) -> GenerationManifestV1:
        """Republish the newest state whose journal still replays.

        A divergent record makes every record after it unreachable: the Core
        state they assume can no longer be rebuilt. Publishing the verified
        prefix trades the unreachable tail for a session that opens again.
        Whatever the prefix left in flight stays in flight, so the republished
        generation is recoverable exactly as a crash mid-turn leaves one, and
        recovery settles it on the usual terms.

        The discarded records are kept aside, because a store that cannot be
        replayed is the only evidence of why it could not be. They are set aside
        only once the repaired generation is published: until then the old
        generation is still the session, and it has to stay loadable.
        """
        stored = self.load()
        self._refuse_log_write(stored)
        truncated = stored.truncated_at(sequence)
        core, transitions = truncated.restore_core_with_transitions(config)
        try:
            checkpoint = cast(dict[str, JsonValue], json.loads(core.checkpoint()))
            inspection = cast(dict[str, JsonValue], json.loads(core.inspect()))
        finally:
            core.close()
        # A prefix that ends mid-turn has to publish the transition its pending
        # Actions belong to, or recovery finds Actions to re-drive and nothing
        # saying what they were driving. The prefix may replay no Core input at
        # all -- the base generation was itself folded mid-turn, and the first
        # journalled record is the one that diverged -- and then the transition
        # to keep is the one that generation already published. A quiescent
        # prefix clears any stale one.
        if inspection.get("status") in {"running", "compacting"}:
            pending_transition = (
                transitions[-1]
                if transitions
                else truncated.runtime_state.pending_transition
            )
        else:
            pending_transition = None
        core_last_input_id = inspection.get("last_input_id")
        if not isinstance(core_last_input_id, int):
            raise HarnessInvalidSessionStoreError(
                self.session_id, "restored Core reported no input cursor"
            )
        # The fold advances the Runtime's sequence to the last record it read and
        # leaves the projection's where the generation published it; a publication
        # states one sequence for both, as every other publisher does here.
        sequence = truncated.runtime_state.snapshot_sequence
        # The prefix may itself have reconfigured the Core, and the checkpoint above
        # was taken after it. Stamping the base generation's configuration would
        # describe that checkpoint by the settings in force before the prefix ran,
        # and the repaired generation has no journal left to correct it.
        replayed = truncated.replayed_config(config)
        runtime_state = truncated.runtime_state.model_copy(
            update={
                "core_last_input_id": core_last_input_id,
                "pending_transition": pending_transition,
                "core_capabilities": replayed.capabilities,
                "core_settings": replayed.settings,
                "core_plugins": list(replayed.plugins),
                "core_system_instructions": replayed.system_instructions,
            }
        )
        projection_state = _record_recovery_in_history(
            truncated.projection_state.model_copy(
                update={"snapshot_sequence": sequence}
            ),
            discarded=(
                len(stored.projection_state.snapshot.history.entries)
                - len(truncated.projection_state.snapshot.history.entries)
            ),
        )
        segment = self.session_root / stored.manifest.recovery_journal_segment.path
        self._quarantine_journal(stored.manifest.generation, segment)
        manifest = self.write_generation(
            checkpoint=checkpoint,
            runtime_state=runtime_state,
            projection_state=projection_state,
        )
        if sequence == stored.manifest.snapshot_sequence:
            # Retaining nothing leaves the new generation naming this very
            # segment, and an existing segment is adopted rather than emptied,
            # so the discarded records have to be cleared out of it.
            #
            # Only once CURRENT names the new generation. Both generations name
            # this path, so a process that dies while it still holds the
            # discarded records leaves a store that loads, diverges where it did
            # before, and is repaired again on the next open. Clearing it first
            # would instead leave CURRENT naming a journal that does not exist,
            # and no later open could get past that.
            _empty_journal_segment(segment)
        return manifest

    def _quarantine_journal(self, generation: str, segment: Path) -> None:
        quarantine = self.session_root / _QUARANTINE_DIRNAME
        try:
            _reject_symlink_components(self.session_root, quarantine)
            quarantine.mkdir(mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
            copy = quarantine / f"{generation}.jsonl"
            copy.write_bytes(segment.read_bytes())
            copy.chmod(0o600)
        except OSError:
            # Diagnostics are worth less than the recovery they document.
            logger.warning(
                "Unified session could not quarantine a diverged journal",
                extra={"session_id": self.session_id, "generation": generation},
            )

    def append_record(self, record_type: str, payload: _StoredModel) -> JournalRecordV1:
        with self._publication_lock, self._journal_capacity_lock:
            return self._append_record_locked(record_type, payload)

    def _append_record_locked(
        self, record_type: str, payload: _StoredModel
    ) -> JournalRecordV1:
        expected_type = _PAYLOAD_TYPES.get(record_type)
        if expected_type is None or not isinstance(payload, expected_type):
            raise TypeError(f"invalid payload for recovery record {record_type!r}")
        stored = self.load()
        self._refuse_log_write(stored)
        previous = stored.journal[-1] if stored.journal else None
        sequence = (
            previous.sequence + 1
            if previous is not None
            else stored.manifest.recovery_journal_segment.first_sequence
        )
        header: dict[str, JsonValue] = {
            "recovery_journal_record_version": 1,
            "sequence": sequence,
            "type": record_type,
            "previous_record_sha256": (
                previous.record_sha256 if previous is not None else None
            ),
        }
        payload_value = payload.model_dump(mode="json", by_alias=True)
        payload_bytes = canonical_json(payload_value)
        header["record_sha256"] = _sha256(_journal_record_bytes(payload_bytes, header))
        data = _journal_record_bytes(payload_bytes, header) + b"\n"
        record = _JOURNAL_RECORD_ADAPTER.validate_python({
            **header,
            "payload": payload_value,
        })
        journal_path = self.session_root / stored.manifest.recovery_journal_segment.path
        self._reject_linked_store(journal_path)
        owner = self._journal_reservation_owner.get()
        owner_bytes = (
            self._journal_capacity_reservations.get(owner, 0)
            if owner is not None
            else 0
        )
        protected_bytes = (
            sum(self._journal_capacity_reservations.values()) - owner_bytes
        )
        written = _append_journal_record(
            journal_path, data, protected_bytes=protected_bytes
        )
        if self._extend_cache(stored, record, journal_path, written):
            self._announce_cached()
        if owner is not None and owner in self._journal_capacity_reservations:
            self._journal_capacity_reservations[owner] = max(0, owner_bytes - written)
        return record

    def _extend_cache(
        self,
        stored: StoredSession,
        record: JournalRecordV1,
        journal_path: Path,
        written: int,
    ) -> bool:
        """Fold a freshly appended record into the cached generation.

        ``_apply_journal`` is a left fold, so folding one record over the cached
        effective state matches replaying the whole journal. Without this, every
        append would invalidate the cache it just used and the next read would
        reparse the entire store.
        """
        with self._cache_lock:
            cached = self._cache
            if cached is None or cached.session is not stored:
                return False
            try:
                stat = os.lstat(journal_path)
            except OSError:
                self._cache = None
                return False
            # Anything other than exactly our own bytes landing on the segment
            # means another writer raced us; fall back to a full reload.
            if cached.key.journal_path != journal_path or (
                stat.st_size != cached.key.journal_size + written
            ):
                self._cache = None
                return False
            try:
                runtime_state, projection_state = _apply_journal(
                    stored.runtime_state, stored.projection_state, (record,)
                )
            except Exception:
                # The record is already durable; let the next full load surface
                # whatever it rejects, exactly as it would without a cache.
                self._cache = None
                return False
            self._cache = _CachedGeneration(
                key=_GenerationCacheKey(
                    current=cached.key.current,
                    journal_path=journal_path,
                    journal_size=stat.st_size,
                    journal_mtime_ns=stat.st_mtime_ns,
                ),
                session=StoredSession(
                    manifest=stored.manifest,
                    checkpoint=stored.checkpoint,
                    runtime_state=runtime_state,
                    projection_state=projection_state,
                    journal=stored.journal + (record,),
                    store_format_minor=stored.store_format_minor,
                    published_runtime_state=stored.published_runtime_state,
                    published_projection_state=stored.published_projection_state,
                ),
            )
        return True

    def journal_bytes(self) -> int:
        stored = self.load()
        journal_path = self.session_root / stored.manifest.recovery_journal_segment.path
        _reject_symlink(journal_path)
        return journal_path.stat().st_size

    def has_journal_capacity(self, required_bytes: int) -> bool:
        if required_bytes < 0:
            raise ValueError("required journal capacity cannot be negative")
        with self._journal_capacity_lock:
            reserved = sum(self._journal_capacity_reservations.values())
            return (
                self.journal_bytes() + reserved + required_bytes <= _MAX_DOCUMENT_BYTES
            )

    def reserve_journal_capacity(self, reservations: dict[str, int]) -> None:
        if any(
            not owner or required_bytes < 0
            for owner, required_bytes in reservations.items()
        ):
            raise ValueError(
                "journal capacity reservations require an owner and nonnegative bytes"
            )
        with self._journal_capacity_lock:
            if set(reservations) & self._journal_capacity_reservations.keys():
                raise ValueError("journal capacity reservation already exists")
            required = sum(reservations.values())
            if not self.has_journal_capacity(required):
                raise HarnessStoreCapacityError(
                    "insufficient reserved journal capacity"
                )
            self._journal_capacity_reservations.update(reservations)

    def restore_journal_capacity(self, owner: str, required_bytes: int) -> None:
        if not owner or required_bytes < 0:
            raise ValueError(
                "journal capacity reservations require an owner and nonnegative bytes"
            )
        with self._journal_capacity_lock:
            if owner in self._journal_capacity_reservations:
                raise ValueError("journal capacity reservation already exists")
            self._journal_capacity_reservations[owner] = required_bytes

    def release_journal_capacity(self, owner: str) -> None:
        with self._journal_capacity_lock:
            self._journal_capacity_reservations.pop(owner, None)

    @property
    def current_journal_reservation_owner(self) -> str | None:
        return self._journal_reservation_owner.get()

    @contextmanager
    def use_journal_reservation(self, owner: str | None) -> Iterator[None]:
        if owner is None:
            yield
            return
        token = self._journal_reservation_owner.set(owner)
        try:
            yield
        finally:
            self._journal_reservation_owner.reset(token)

    def holds_command(self, client_command_id: str) -> bool:
        """Whether a command was reserved under this ID, whatever its outcome."""
        return _receipt_of(self.load(), client_command_id) is not None

    def reserve_command(
        self,
        client_command_id: str,
        method: str,
        params: dict[str, JsonValue],
        *,
        abandon_on_restart: bool = False,
    ) -> CommandReservation:
        stored = self.load()
        params_sha256 = sha256_json(params)
        existing = _receipt_of(stored, client_command_id)
        if existing is not None:
            if existing.method != method or existing.params_sha256 != params_sha256:
                raise HarnessCommandConflictError(client_command_id)
            if existing.state == "failed":
                # An abandoned receipt already has its outcome. Reserving over it
                # would leave the journal with a success for a command that is
                # not reserved, which no reader can fold.
                raise HarnessCommandConflictError(
                    client_command_id, "already abandoned"
                )
            return CommandReservation(
                newly_reserved=False,
                completed=existing.state == "succeeded",
                response=existing.response if existing.state == "succeeded" else None,
            )
        self.append_record(
            "command_reserved",
            CommandReservedPayloadV1(
                client_command_id=client_command_id,
                method=method,
                params=params,
                params_sha256=params_sha256,
                abandon_on_restart=abandon_on_restart,
            ),
        )
        return CommandReservation(newly_reserved=True)

    def _reserved_internal_receipts(self, namespace: str) -> list[CommandReceiptV1]:
        """The namespace's open reservations, oldest first.

        An internal ID is its namespace followed by the zero-padded journal
        sequence that allocated it, and only that shape counts: a client picks
        its own command IDs, so a prefix match would let one addressed
        ``capabilities:...`` be mistaken for a command this Runtime issued.
        """
        pattern = re.compile(rf"^{re.escape(namespace)}:[0-9]{{16}}$")
        return [
            receipt
            for receipt in self.load().runtime_state.command_receipts
            if receipt.state == "reserved" and pattern.match(receipt.client_command_id)
        ]

    def pending_internal_command(self, namespace: str) -> PendingInternalCommand | None:
        """The namespace's resumable reservation, if it has one.

        A reservation written without the parameters to resume it is reported by
        ``orphaned_internal_commands`` instead, because recovery runs through
        here: stores an earlier build wrote that way would otherwise fail every
        restore for the rest of their lives. Two open reservations in one
        namespace is a different matter -- IDs are allocated one at a time and
        reused until answered, so it means something upstream is broken and the
        read says so rather than picking one.
        """
        reserved = self._reserved_internal_receipts(namespace)
        if len(reserved) > 1:
            raise HarnessInvalidSessionStoreError(
                self.session_id,
                "multiple pending internal commands share one namespace",
            )
        if not reserved:
            return None
        receipt = reserved[0]
        if receipt.params is None:
            return None
        return PendingInternalCommand(
            client_command_id=receipt.client_command_id,
            method=receipt.method,
            params=dict(receipt.params),
        )

    def orphaned_internal_commands(
        self, namespace: str
    ) -> tuple[OrphanedInternalCommand, ...]:
        """The namespace's open reservations no caller can finish.

        One shape qualifies: a reservation folded into a snapshot by a build
        that did not carry its parameters across. That population is closed --
        this build writes them -- so a session still reporting one after the
        upgrade means something new is dropping them.
        """
        return tuple(
            OrphanedInternalCommand(
                client_command_id=receipt.client_command_id,
                reason="the reservation was written without the parameters to resume it",
            )
            for receipt in self._reserved_internal_receipts(namespace)
            if receipt.params is None
        )

    def reservations_to_abandon_on_restart(self) -> tuple[OrphanedInternalCommand, ...]:
        """Open reservations marked to be settled as failed if a restart finds them."""
        return tuple(
            OrphanedInternalCommand(
                client_command_id=receipt.client_command_id,
                reason="nothing will re-send this command after a restart",
            )
            for receipt in self.load().runtime_state.command_receipts
            if receipt.state == "reserved" and receipt.abandon_on_restart
        )

    def reserved_turn_starts_core_took(self) -> tuple[str, ...]:
        """Open ``turn/start`` reservations whose user message Core already took.

        The Runtime reserves and applies a command under one lock, and every user
        message reaches Core through a command of its own. So a reservation the
        journal still holds took the first user message recorded after it and
        before the next reservation, if any. One the journal no longer holds was
        folded after it was made: by its own command, right before Core took its
        input, or later in the turn it started. Either way Core took it, unless
        a process stopped between that fold and the input and a later process
        folded the reservation again; that start is taken for one Core took.
        """
        stored = self.load()
        reserved = [
            receipt.client_command_id
            for receipt in stored.runtime_state.command_receipts
            if receipt.state == "reserved" and receipt.method == "turn/start"
        ]
        journalled = {
            record.payload.client_command_id
            for record in stored.journal
            if isinstance(record, CommandReservedRecordV1)
        }
        taken = [command_id for command_id in reserved if command_id not in journalled]
        candidate: str | None = None
        for record in stored.journal:
            if isinstance(record, CommandReservedRecordV1):
                command_id = record.payload.client_command_id
                candidate = command_id if command_id in reserved else None
            elif (
                candidate is not None
                and isinstance(record, CoreInputRecordV1)
                and isinstance(record.payload.input.command, RustUserMessageEvent)
            ):
                taken.append(candidate)
                candidate = None
        return tuple(taken)

    def resolve_internal_command_id(self, namespace: str) -> str:
        """Reuse an interrupted operation or allocate its next durable sequence ID."""
        pending = self.pending_internal_command(namespace)
        if pending is not None:
            return pending.client_command_id
        stored = self.load()
        self._refuse_log_write(stored)
        previous = stored.journal[-1] if stored.journal else None
        sequence = (
            previous.sequence + 1
            if previous is not None
            else stored.manifest.recovery_journal_segment.first_sequence
        )
        return f"{namespace}:{sequence:016d}"

    def succeed_command(
        self, client_command_id: str, response: JsonValue
    ) -> ReceiptSucceededRecordV1:
        record = self.append_record(
            "receipt_succeeded",
            ReceiptSucceededPayloadV1(
                client_command_id=client_command_id, response=response
            ),
        )
        if not isinstance(record, ReceiptSucceededRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def fail_command(
        self, client_command_id: str, reason: str
    ) -> ReceiptFailedRecordV1:
        """Settle a reservation whose command will never be applied.

        The outcome of an abandoned command is as durable as the outcome of one
        that ran: an unsettled reservation holds the store off quiescence, which
        blocks compaction, export and every operation derived from them.
        """
        record = self.append_record(
            "receipt_failed",
            ReceiptFailedPayloadV1(client_command_id=client_command_id, reason=reason),
        )
        if not isinstance(record, ReceiptFailedRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def record_core_input(
        self,
        input: RustHarnessInput,
        transition: RustSessionTransition,
        checkpoint_capabilities: RustHarnessCapabilitySet | None = None,
        checkpoint_settings: RustHarnessSettings | None = None,
        checkpoint_plugins: Sequence[RustPluginContextDefinition] | None = None,
        checkpoint_system_instructions: str | None = None,
    ) -> CoreInputRecordV1:
        stored = self.load()
        for existing in reversed(stored.journal):
            if not isinstance(existing, CoreInputRecordV1):
                continue
            if existing.payload.input.input_id != input.input_id:
                continue
            payload = CoreInputPayloadV1(
                input=input,
                transition_sha256=transition_sha256(transition),
                replay_transition_sha256=_replay_transition_sha256(transition),
                checkpoint_capabilities=existing.payload.checkpoint_capabilities,
                checkpoint_settings=existing.payload.checkpoint_settings,
                checkpoint_plugins=existing.payload.checkpoint_plugins,
                checkpoint_system_instructions=(
                    existing.payload.checkpoint_system_instructions
                ),
                # Taken from the record rather than recomputed, like the
                # baselines above: a record written before shapes were stored has
                # none, and recomputing one here would make every retry against
                # an older journal look like a conflicting rewrite.
                transition_shape=existing.payload.transition_shape,
            )
            if existing.payload != payload:
                raise HarnessInvalidSessionStoreError(
                    self.session_id, "conflicting Core input persistence retry"
                )
            return existing
        opens_generation = not any(
            isinstance(record, CoreInputRecordV1) for record in stored.journal
        )
        payload = CoreInputPayloadV1(
            input=input,
            transition_sha256=transition_sha256(transition),
            replay_transition_sha256=_replay_transition_sha256(transition),
            transition_shape=transition_shape(transition),
        )
        if opens_generation:
            payload = payload.model_copy(
                update=_unrecorded_baselines(
                    stored,
                    capabilities=checkpoint_capabilities,
                    settings=checkpoint_settings,
                    plugins=(
                        list(checkpoint_plugins)
                        if checkpoint_plugins is not None
                        else None
                    ),
                    system_instructions=checkpoint_system_instructions,
                )
            )
        try:
            record = self.append_record("core_input", payload)
        except Exception:
            for existing in reversed(self.load().journal):
                if (
                    isinstance(existing, CoreInputRecordV1)
                    and existing.payload == payload
                ):
                    return existing
            raise
        if not isinstance(record, CoreInputRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def record_action_intent(
        self,
        *,
        action_id: str,
        kind: Literal[
            "completion", "tool", "hook", "process", "callback", "child", "filesystem"
        ],
        request: JsonValue,
        recovery_mode: Literal[
            "reconnect_or_fail", "redeliver", "idempotent_retry", "reconcile", "fail"
        ],
        lease_id: str | None = None,
    ) -> ActionIntentRecordV1:
        if kind == "completion":
            request = _without_model_input(request)
        record = self.append_record(
            "action_intent",
            ActionIntentPayloadV1(
                action_id=action_id,
                kind=kind,
                request_sha256=sha256_json(request),
                request=request,
                recovery_mode=recovery_mode,
                lease_id=lease_id,
            ),
        )
        if not isinstance(record, ActionIntentRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def record_process_operation_dispatched(
        self,
        *,
        action_id: str,
        manager_instance_id: str,
        request_sha256: str,
        prepared_start: PreparedProcessStartV1 | None = None,
    ) -> ProcessOperationDispatchedRecordV1 | None:
        payload = ProcessOperationDispatchedPayloadV1(
            action_id=action_id,
            manager_instance_id=manager_instance_id,
            request_sha256=request_sha256,
            prepared_start=prepared_start,
        )
        stored = self.load()
        action = next(
            (
                item
                for item in stored.runtime_state.actions
                if item.action_id == action_id
            ),
            None,
        )
        if action is not None and action.process_manager_instance_id is not None:
            if (
                action.process_manager_instance_id != manager_instance_id
                or action.process_request_sha256 != request_sha256
                or action.prepared_process_start != prepared_start
            ):
                raise HarnessInvalidSessionStoreError(
                    self.session_id, "conflicting process dispatch persistence retry"
                )
            return next(
                (
                    record
                    for record in reversed(stored.journal)
                    if isinstance(record, ProcessOperationDispatchedRecordV1)
                    and record.payload == payload
                ),
                None,
            )
        try:
            record = self.append_record("process_operation_dispatched", payload)
        except Exception:
            stored = self.load()
            action = next(
                (
                    item
                    for item in stored.runtime_state.actions
                    if item.action_id == action_id
                ),
                None,
            )
            if (
                action is not None
                and action.process_manager_instance_id == manager_instance_id
                and action.process_request_sha256 == request_sha256
                and action.prepared_process_start == prepared_start
            ):
                return next(
                    (
                        existing
                        for existing in reversed(stored.journal)
                        if isinstance(existing, ProcessOperationDispatchedRecordV1)
                        and existing.payload == payload
                    ),
                    None,
                )
            raise
        if not isinstance(record, ProcessOperationDispatchedRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def record_process_state(
        self, process: ManagedProcessV1
    ) -> ProcessStateChangedRecordV1 | None:
        stored = self.load()
        existing_process = next(
            (
                item
                for item in stored.runtime_state.processes
                if item.process_id == process.process_id
            ),
            None,
        )
        if existing_process == process:
            return next(
                (
                    record
                    for record in reversed(stored.journal)
                    if isinstance(record, ProcessStateChangedRecordV1)
                    and record.payload.process == process
                ),
                None,
            )
        try:
            record = self.append_record(
                "process_state_changed", ProcessStateChangedPayloadV1(process=process)
            )
        except Exception:
            stored = self.load()
            if any(item == process for item in stored.runtime_state.processes):
                return next(
                    (
                        existing
                        for existing in reversed(stored.journal)
                        if isinstance(existing, ProcessStateChangedRecordV1)
                        and existing.payload.process == process
                    ),
                    None,
                )
            raise
        if not isinstance(record, ProcessStateChangedRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def reconcile_orphaned_processes(self) -> tuple[ManagedProcessV1, ...]:
        stored = self.load()
        process_ids = {process.process_id for process in stored.runtime_state.processes}
        reconciled = [
            process.model_copy(
                update={
                    "status": "orphaned",
                    "exit_code": None,
                    "finished_at": max(
                        _timestamp(), process.started_at or process.created_at
                    ),
                }
            )
            for process in stored.runtime_state.processes
            if process.status == "running"
        ]
        reconciled.extend(
            ManagedProcessV1(
                process_id=prepared.process_id,
                start_action_id=prepared.start_action_id,
                start_call_id=prepared.start_call_id,
                manager_instance_id=prepared.manager_instance_id,
                command=prepared.command,
                cwd=prepared.cwd,
                command_environment=prepared.command_environment,
                pty_backend=None,
                start_outcome="failed",
                start_failure_stage="recovery",
                status="orphaned",
                exit_code=None,
                created_at=prepared.created_at,
                started_at=None,
                finished_at=max(_timestamp(), prepared.created_at),
                description=prepared.description,
            )
            for action in stored.runtime_state.actions
            if action.state in {"pending", "running"}
            and (prepared := action.prepared_process_start) is not None
            and prepared.process_id not in process_ids
        )
        for process in sorted(reconciled, key=lambda item: item.process_id):
            self.record_process_state(process)
        return tuple(reconciled)

    def record_process_notification_submitted(
        self, process_id: str, notification_id: str
    ) -> ProcessNotificationSubmittedRecordV1 | None:
        payload = ProcessNotificationSubmittedPayloadV1(
            process_id=process_id, notification_id=notification_id
        )
        stored = self.load()
        submitted = next(
            (
                item
                for item in stored.runtime_state.submitted_process_notifications
                if item.process_id == process_id
            ),
            None,
        )
        if submitted is not None:
            if submitted.notification_id != notification_id:
                raise HarnessInvalidSessionStoreError(
                    self.session_id,
                    "conflicting process notification persistence retry",
                )
            return next(
                (
                    record
                    for record in reversed(stored.journal)
                    if isinstance(record, ProcessNotificationSubmittedRecordV1)
                    and record.payload == payload
                ),
                None,
            )
        try:
            record = self.append_record("process_notification_submitted", payload)
        except Exception:
            stored = self.load()
            if any(
                item.process_id == process_id
                and item.notification_id == notification_id
                for item in stored.runtime_state.submitted_process_notifications
            ):
                return next(
                    (
                        existing
                        for existing in reversed(stored.journal)
                        if isinstance(existing, ProcessNotificationSubmittedRecordV1)
                        and existing.payload == payload
                    ),
                    None,
                )
            raise
        if not isinstance(record, ProcessNotificationSubmittedRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def record_action_result(
        self,
        action_id: str,
        result: JsonValue,
        *,
        failed: bool = False,
        approval: ApprovalRecordV1 | None = None,
    ) -> ActionResultRecordV1 | None:
        payload = ActionResultPayloadV1(
            action_id=action_id,
            state="failed" if failed else "succeeded",
            result=result,
            approval=approval,
        )
        for existing in reversed(self.load().journal):
            if not isinstance(existing, ActionResultRecordV1):
                continue
            if existing.payload.action_id != action_id:
                continue
            if existing.payload != payload:
                raise HarnessInvalidSessionStoreError(
                    self.session_id, "conflicting Action result persistence retry"
                )
            return existing
        try:
            record = self.append_record("action_result", payload)
        except Exception:
            stored = self.load()
            action = next(
                (
                    item
                    for item in stored.runtime_state.actions
                    if item.action_id == action_id
                ),
                None,
            )
            if (
                action is not None
                and action.state == payload.state
                and action.result == result
                and action.approval == approval
            ):
                return next(
                    (
                        existing
                        for existing in reversed(stored.journal)
                        if isinstance(existing, ActionResultRecordV1)
                        and existing.payload == payload
                    ),
                    None,
                )
            raise
        if not isinstance(record, ActionResultRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def register_callback(
        self, callback_id: str, kind: str, routing: dict[str, JsonValue]
    ) -> CallbackRegisteredRecordV1:
        record = self.append_record(
            "callback_registered",
            CallbackRegisteredPayloadV1(
                callback_id=callback_id, kind=kind, routing=routing
            ),
        )
        if not isinstance(record, CallbackRegisteredRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def resolve_callback(
        self, callback_id: str, result: JsonValue, *, failed: bool = False
    ) -> CallbackResolvedRecordV1 | None:
        """Journal a callback result, or nothing when no registration is pending.

        A callback is settled once: the first result stands. A late result, such
        as an interrupt closing a callback whose answer already landed, is
        dropped rather than journalled, because a reader that enforces one
        result per registration could then never load the store again.
        """
        payload = CallbackResolvedPayloadV1(
            callback_id=callback_id,
            state="failed" if failed else "resolved",
            result=result,
        )
        with self._publication_lock, self._journal_capacity_lock:
            callback = next(
                (
                    item
                    for item in self.load().runtime_state.callbacks
                    if item.callback_id == callback_id
                ),
                None,
            )
            if callback is None or callback.state != "pending":
                return None
            record = self.append_record("callback_resolved", payload)
        if not isinstance(record, CallbackResolvedRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def advance_projection(
        self, watermark: int, snapshot: PublicSessionState
    ) -> ProjectionAdvancedRecordV1:
        record = self.append_record(
            "projection_advanced",
            ProjectionAdvancedPayloadV1(watermark=watermark, snapshot=snapshot),
        )
        if not isinstance(record, ProjectionAdvancedRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def advance_projection_delta(
        self,
        watermark: int,
        delta: ProjectionDelta,
        session_api: SessionApiFactsV1 | None = None,
    ) -> ProjectionDeltaRecordV1:
        """Journal a projection advance as a structured delta.

        The delta carries only what changed, so journal growth is linear in
        session length instead of re-serializing the full history each advance.
        ``session_api`` carries only the Session API facts this advance added.
        """
        record = self.append_record(
            "projection_delta",
            ProjectionDeltaPayloadV1(
                watermark=watermark, delta=delta, session_api=session_api
            ),
        )
        if not isinstance(record, ProjectionDeltaRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def relocate_session(
        self,
        metadata: SessionMetadataV1,
        plugin_lock: PluginLockV1,
        watermark: int,
        delta: ProjectionDelta,
    ) -> SessionRelocatedRecordV1:
        """Atomically update location, plugin lock, and public checkpoint."""
        record = self.append_record(
            "session_relocated",
            SessionRelocatedPayloadV1(
                metadata=metadata,
                plugin_lock=plugin_lock,
                watermark=watermark,
                delta=delta,
            ),
        )
        if not isinstance(record, SessionRelocatedRecordV1):
            raise TypeError("journal record parser returned the wrong type")
        return record

    def update_session_metadata(
        self, metadata: SessionMetadataV1
    ) -> SessionRelocatedRecordV1:
        """Journal new session metadata, keeping the plugin lock and projection.

        The metadata is journalled rather than republished so that a session
        stopped mid-Turn keeps that Turn recoverable.
        """
        stored = self.load()
        return self.relocate_session(
            metadata,
            stored.runtime_state.plugin_lock,
            stored.projection_state.watermark,
            (),
        )


def empty_runtime_state(  # noqa: PLR0913 - explicit Runtime state fields
    session_id: str,
    *,
    snapshot_sequence: int,
    plugin_lock: PluginLockV1,
    cwd: str | None = "",
    pins: dict[str, str | None] | None = None,
    root_session_id: str | None = None,
    parent_session_id: str | None = None,
    hook_bindings: list[RustHarnessHookBinding] | None = None,
    identity: SessionIdentity | None = None,
    subagents: SubagentRuntimeState | None = None,
    subagent_spawn_key: str | None = None,
    subagent_template_digest: str | None = None,
    subagent_policy_ceiling_digest: str | None = None,
    storage_lifetime: Literal["persistent", "ephemeral"] = "persistent",
) -> RuntimeStateV3:
    resolved_root_session_id = root_session_id or session_id
    if identity is None:
        identity = (
            RootSessionIdentity(
                session_id=session_id, root_session_id=resolved_root_session_id
            )
            if parent_session_id is None
            else ForkSessionIdentity(
                session_id=session_id,
                root_session_id=resolved_root_session_id,
                parent_session_id=parent_session_id,
            )
        )
    return RuntimeStateV3(
        session_id=session_id,
        storage_lifetime=storage_lifetime,
        session_metadata=SessionMetadataV1(
            cwd=cwd,
            root_session_id=resolved_root_session_id,
            parent_session_id=parent_session_id,
            subagent_spawn_key=subagent_spawn_key,
            subagent_template_digest=subagent_template_digest,
            subagent_policy_ceiling_digest=subagent_policy_ceiling_digest,
            hook_bindings=list(hook_bindings or []),
        ).model_copy(update=pins or {}),
        identity=identity,
        subagents=subagents,
        snapshot_sequence=snapshot_sequence,
        command_receipts=[],
        actions=[],
        callbacks=[],
        provider_operations=[],
        processes=[],
        submitted_process_notifications=[],
        plugin_lock=plugin_lock,
        children=[],
    )


def _load_runtime_state(
    value: JsonValue, _projection: ProjectionStateV1
) -> RuntimeStateV3:
    if not isinstance(value, dict):
        raise ValueError("runtime state must be an object")
    version = value.get("runtime_state_version")
    if version != _RUNTIME_STATE_VERSION:
        raise ValueError(f"unsupported Runtime state version: {version!r}")
    return RuntimeStateV3.model_validate(value)


def _receipt_of(
    stored: StoredSession, client_command_id: str
) -> CommandReceiptV1 | None:
    """The receipt the session keeps under ``client_command_id``, if any."""
    return next(
        (
            receipt
            for receipt in stored.runtime_state.command_receipts
            if receipt.client_command_id == client_command_id
        ),
        None,
    )


def history_fingerprint(history: list[InteropHistoryMessageV1]) -> str:
    return sha256_json(
        cast(
            JsonValue,
            [
                item.model_dump(mode="json", by_alias=True, exclude_none=True)
                for item in history
            ],
        )
    )


def committed_history(
    source: InteropSourceV1, history: list[InteropHistoryMessageV1]
) -> CommittedHistoryV1:
    # Constructed rather than validated: the validator's one job is to re-derive
    # the fingerprint and compare, and the fingerprint was just computed here from
    # the same list. Both callers hand over history that came through
    # ``_INTEROP_HISTORY_ADAPTER``, so the check being skipped cannot fail. It
    # still runs where it means something -- on the parse path, where the digest
    # is a claim rather than something we derived.
    return CommittedHistoryV1.model_construct(
        source=source, history=history, history_sha256=history_fingerprint(history)
    )


def checkpoint_messages(checkpoint: dict[str, JsonValue]) -> list[JsonValue]:
    """The Core's context messages, or a reason the checkpoint has none to give."""
    context = checkpoint.get("context")
    if not isinstance(context, dict):
        raise ValueError("Core checkpoint has no context")
    raw_messages = cast(dict[str, JsonValue], context).get("messages")
    if not isinstance(raw_messages, list):
        raise ValueError("Core checkpoint context has no messages")
    return cast(list[JsonValue], raw_messages)


def committed_history_from_checkpoint(
    source: InteropSourceV1, checkpoint: dict[str, JsonValue]
) -> CommittedHistoryV1:
    """The interop export a generation would have carried, read off its checkpoint.

    The Core keeps assistant turns under `content` and the interop schema keeps
    them under `parts`; the two differ in shape rather than in what they hold, so
    the export a generation used to store is recoverable from the checkpoint
    stored beside it. Deriving it here is what lets a generation stop carrying a
    second copy of the whole conversation.
    """
    return committed_history(source, history_from_checkpoint(checkpoint))


def history_from_checkpoint(
    checkpoint: dict[str, JsonValue],
) -> list[InteropHistoryMessageV1]:
    """The interop history of a checkpoint, one message per context message."""
    normalized: list[JsonValue] = []
    for item in checkpoint_messages(checkpoint):
        if not isinstance(item, dict):
            raise ValueError("Core checkpoint contains an invalid context message")
        raw_message = cast(dict[str, JsonValue], item).get("message")
        if not isinstance(raw_message, dict):
            raise ValueError("Core checkpoint contains an invalid context message")
        message = dict(cast(dict[str, JsonValue], raw_message))
        if message.get("role") == "assistant":
            raw_parts = message.pop("content", [])
            if not isinstance(raw_parts, list):
                raise ValueError("Core checkpoint contains invalid assistant content")
            message["parts"] = [
                (
                    {"type": "content", "content": part}
                    if isinstance(part, dict)
                    and part.get("type") in _CONTENT_PART_TYPES
                    else part
                )
                for part in cast(list[JsonValue], raw_parts)
            ]
        normalized.append(cast(JsonValue, message))
    return _INTEROP_HISTORY_ADAPTER.validate_python(normalized)


def canonical_json(value: JsonValue) -> bytes:
    # RFC 8785, except that integers of any magnitude are written exactly.
    standard = _standard_encoder_form(value)
    if standard is not _FALLBACK_ONLY:
        try:
            return json.dumps(
                standard, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        except UnicodeEncodeError:
            pass
    sink = io.BytesIO()
    _dump_with_exact_integers(value, sink)
    return sink.getvalue()


def _dump_with_exact_integers(value: JsonValue, sink: io.BytesIO) -> None:
    match value:
        case bool():
            rfc8785.dump(value, sink)
        case int():
            sink.write(str(int(value)).encode())
        case list():
            sink.write(b"[")
            for index, item in enumerate(value):
                if index:
                    sink.write(b",")
                _dump_with_exact_integers(item, sink)
            sink.write(b"]")
        case dict():
            sink.write(b"{")
            members = sorted(value.items(), key=lambda item: item[0].encode("utf-16be"))
            for index, (key, nested) in enumerate(members):
                if index:
                    sink.write(b",")
                rfc8785.dump(key, sink)
                sink.write(b":")
                _dump_with_exact_integers(nested, sink)
            sink.write(b"}")
        case _:
            rfc8785.dump(value, sink)


_FALLBACK_ONLY: Any = object()
# Python's `repr` switches to exponent notation below this magnitude; ES6 only
# does below 1e-6, so smaller fractions take the fallback.
_MIN_FIXED_NOTATION_FLOAT = 1e-4


def _standard_encoder_form(value: JsonValue) -> JsonValue:
    """What `json.dumps` must encode to emit exactly the canonical form.

    Everything the store persists is digested, and the documents being digested
    hold whole conversations, so canonicalization is most of what a load costs.
    The standard library encoder is several times faster than the pure-Python
    canonicalizer and agrees with it byte for byte -- but only away from the
    places they part ways. Floats: both print the shortest round-tripping
    digits, but ES6 prints an integral float without ``.0`` and switches to
    exponent notation at other magnitudes than `repr`, so integral floats are
    encoded as the integers they equal and fractions below
    ``_MIN_FIXED_NOTATION_FLOAT`` fall back. Object keys past ASCII (RFC 8785
    orders them by UTF-16 code unit, Python by code point) fall back too, as do
    non-finite floats, which RFC 8785 rejects.

    Exact type checks rather than `isinstance`, so that an exotic subclass takes
    the fallback instead of an encoder that may not agree about it.
    """
    integral_floats = False
    pending: list[JsonValue] = [value]
    while pending:
        item = pending.pop()
        item_type = type(item)
        if item_type is str or item_type is int or item is None or item_type is bool:
            continue
        if item_type is dict:
            for key, nested in cast(dict[str, JsonValue], item).items():
                if type(key) is not str or not key.isascii():
                    return _FALLBACK_ONLY
                pending.append(nested)
            continue
        if item_type is list:
            pending.extend(cast(list[JsonValue], item))
            continue
        if item_type is float:
            number = cast(float, item)
            if number.is_integer():
                if abs(number) > _MAX_SAFE_JSON_INTEGER:
                    return _FALLBACK_ONLY
                integral_floats = True
                continue
            if _MIN_FIXED_NOTATION_FLOAT <= abs(number) < float("inf"):
                continue
        return _FALLBACK_ONLY
    return _integral_floats_as_ints(value) if integral_floats else value


def _integral_floats_as_ints(value: JsonValue) -> JsonValue:
    # Only containers on the way to an integral float are copied: a whole
    # transcript is otherwise duplicated for one float in its metadata.
    value_type = type(value)
    if value_type is float and cast(float, value).is_integer():
        return int(cast(float, value))
    if value_type is dict:
        document = cast(dict[str, JsonValue], value)
        rewritten: dict[str, JsonValue] | None = None
        for key, nested in document.items():
            converted = _integral_floats_as_ints(nested)
            if converted is not nested:
                if rewritten is None:
                    rewritten = dict(document)
                rewritten[key] = converted
        return document if rewritten is None else rewritten
    if value_type is list:
        items = cast(list[JsonValue], value)
        converted_items: list[JsonValue] | None = None
        for index, item in enumerate(items):
            converted = _integral_floats_as_ints(item)
            if converted is not item:
                if converted_items is None:
                    converted_items = list(items)
                converted_items[index] = converted
        return items if converted_items is None else converted_items
    return value


def sha256_json(value: JsonValue) -> str:
    return _sha256(canonical_json(value))


def transition_sha256(transition: RustSessionTransition) -> str:
    return sha256_json(_digest_value(transition))


def _digest_value(transition: RustSessionTransition) -> dict[str, Any]:
    """The transition as every digest sees it.

    A tool's duration, in a post-tool hook's input or on a committed result, is
    Host time that replay measures again, and journals recorded before Core
    measured it lack the field, so no digest covers it. Nor does one cover a
    model-call hook's context usage, for the reasons ``_drop_hook_context`` gives.
    """
    value = cast(dict[str, Any], transition.model_dump(mode="json", by_alias=True))
    for observation in value["observations"]:
        if observation["type"] == "tool_result_committed":
            observation.pop("duration_ms", None)
    if isinstance(transition.next, RustActionsNextAction):
        for directive, dumped in zip(
            transition.next.directives, value["next"]["directives"], strict=True
        ):
            if not isinstance(directive, RustDispatchActionDirective):
                continue
            if isinstance(directive.action, RustPostToolCallHookAction):
                del dumped["action"]["input"]["duration_ms"]
            if isinstance(
                directive.action,
                (RustPostLlmCallHookAction, RustPostAgentTurnHookAction),
            ):
                _drop_hook_context(dumped["action"])
    return value


def _replay_transition_sha256(
    transition: RustSessionTransition, *, include_committed_calls: bool = True
) -> str:
    return _digest_with_llm_actions_normalized(
        transition,
        _normalize_llm_action_for_replay,
        include_committed_calls=include_committed_calls,
    )


def _replay_transition_sha256_with_model_input(
    transition: RustSessionTransition, *, include_committed_calls: bool = True
) -> str:
    return _digest_with_llm_actions_normalized(
        transition,
        _normalize_llm_action_for_replay_with_model_input,
        include_committed_calls=include_committed_calls,
    )


def _digest_with_llm_actions_normalized(
    transition: RustSessionTransition,
    normalize: Callable[[dict[str, JsonValue]], None],
    *,
    include_committed_calls: bool = True,
) -> str:
    value = _digest_value(transition)
    if not include_committed_calls:
        observations = value.get("observations")
        if isinstance(observations, list):
            for observation in observations:
                if (
                    isinstance(observation, dict)
                    and observation.get("type") == "tool_result_committed"
                ):
                    observation.pop("call", None)

    next_action = value.get("next")
    if not isinstance(next_action, dict) or next_action.get("type") != "actions":
        return sha256_json(value)
    directives = next_action.get("directives")
    if not isinstance(directives, list):
        return sha256_json(value)
    for directive in directives:
        if not isinstance(directive, dict):
            continue
        action = directive.get("action")
        if not isinstance(action, dict) or action.get("type") != "llm_call":
            continue
        normalize(action)
    return sha256_json(value)


def _transition_matches_recorded_digest(
    transition: RustSessionTransition,
    payload: CoreInputPayloadV1,
    durable_actions: list[RuntimeActionV1],
) -> bool:
    if _transition_matches_digest(transition, payload, durable_actions):
        return True
    # Journals recorded before replies required token usage: the reply read
    # back with the zero usage, which the transition now carries wherever the
    # reply's usage is copied.
    without_zero_usage = _without_zero_reply_usage(transition)
    # Journals recorded before Core flagged the calls it runs and named a
    # program's call as the parent of the calls it makes.
    without_call_routing = _without_tool_call_routing(transition)
    older_shapes = [without_zero_usage, without_call_routing]
    if without_zero_usage is not None:
        older_shapes.append(_without_tool_call_routing(without_zero_usage))
    return any(
        shape is not None
        and _transition_matches_digest(shape, payload, durable_actions)
        for shape in older_shapes
    )


def _without_zero_reply_usage(
    transition: RustSessionTransition,
) -> RustSessionTransition | None:
    """The transition with each copy of a reply's zero usage as no usage.

    Core copies a reply's usage into the committed candidate, into the candidate
    a completion hook receives, and into the compaction it summarised.
    """
    value = cast(
        dict[str, JsonValue], transition.model_dump(mode="json", by_alias=True)
    )
    holders: list[dict[str, JsonValue]] = []
    observations = value.get("observations")
    for observation in observations if isinstance(observations, list) else []:
        if not isinstance(observation, dict):
            continue
        if observation.get("type") == "context_compacted":
            holders.append(observation)
        if isinstance(candidate := observation.get("candidate"), dict):
            holders.append(candidate)
    next_action = value.get("next")
    directives = (
        next_action.get("directives") if isinstance(next_action, dict) else None
    )
    for directive in directives if isinstance(directives, list) else []:
        action = directive.get("action") if isinstance(directive, dict) else None
        hook_input = action.get("input") if isinstance(action, dict) else None
        candidate = (
            hook_input.get("candidate") if isinstance(hook_input, dict) else None
        )
        if isinstance(candidate, dict):
            holders.append(candidate)
    changed = False
    for holder in holders:
        if holder.get("usage") == _ZERO_USAGE:
            holder["usage"] = None
            changed = True
    return RustSessionTransition.model_validate(value) if changed else None


_TOOL_CALL_ROUTING_FIELDS = {
    "runtime_builtin_tool_call": "parent_call_id",
    "provided_tool_call": "parent_call_id",
    "tool_execution_started": "executed_by_core",
}


def _without_tool_call_routing(
    transition: RustSessionTransition,
) -> RustSessionTransition | None:
    """The transition without the fields that say which call Core runs or made it.

    They only place a call's span, so a journal recorded without them holds the
    same decision.
    """
    value = cast(
        dict[str, JsonValue], transition.model_dump(mode="json", by_alias=True)
    )
    holders = [
        cast(dict[str, JsonValue], observation)
        for observation in cast(list[JsonValue], value["observations"])
    ]
    next_action = cast(dict[str, JsonValue], value["next"])
    for directive in cast(list[JsonValue], next_action.get("directives", [])):
        action = cast(dict[str, JsonValue], directive).get("action")
        if isinstance(action, dict):
            holders.append(action)
    changed = False
    for holder in holders:
        field = _TOOL_CALL_ROUTING_FIELDS.get(str(holder.get("type")))
        if field is not None and holder.pop(field, None) is not None:
            changed = True
    return RustSessionTransition.model_validate(value) if changed else None


def _transition_matches_digest(
    transition: RustSessionTransition,
    payload: CoreInputPayloadV1,
    durable_actions: list[RuntimeActionV1],
) -> bool:
    if transition_sha256(transition) == payload.transition_sha256:
        return True
    if payload.replay_transition_sha256 is not None:
        recorded = payload.replay_transition_sha256
        if (
            # Journals recorded before the model input left the digest.
            _replay_transition_sha256_with_model_input(transition) == recorded
            or _replay_transition_sha256(transition) == recorded
        ):
            return True

        # Journals recorded before committed observations carried their effective call.
        return (
            _replay_transition_sha256_with_model_input(
                transition, include_committed_calls=False
            )
            == recorded
            or _replay_transition_sha256(transition, include_committed_calls=False)
            == recorded
        )
    legacy_digest = _legacy_transition_sha256(transition, durable_actions)
    return legacy_digest == payload.transition_sha256


# What Core reports about the user input a `pre_agent_turn` Hook held: how it settles,
# once, when the Hook passes it on or the Turn ends while the Hook holds it. An earlier
# Core reported nothing about that input.
_HELD_INPUT_SETTLED = frozenset({"turn_input_settled"})


def _turn_start_move(
    recorded: TransitionShapeV1,
    transition: RustSessionTransition,
    command: RustEvent,
    hooks_started_on_replay: set[str],
) -> list[str] | None:
    """The pre_agent_turn Hooks whose request now reports the Turn's start, or None if replay reached another decision.

    Core reports a Turn's start with its `pre_agent_turn` Hook request (ADR 0046); earlier
    releases reported it with the Hook's answer, and nothing about the input the Hook held.
    Replaying a journal they wrote, the request reports a start its record lacks. The
    transition that ends the hold, the Hook's answer or an interrupt or failure of its Turn,
    reports the held input's settling its record lacks, and an answer lacks the start its
    record holds; the Turn and every Action are the same. Any other `turn_started` or
    settling difference is a different decision.
    TODO(once journals written by releases before ADR 0046 are no longer replayed): compare
    the shapes directly.
    """
    replayed = transition_shape(transition)
    if recorded == replayed:
        return []

    def without(shape: TransitionShapeV1, kinds: set[str]) -> TransitionShapeV1:
        observations = [kind for kind in shape.observations if kind not in kinds]
        return shape.model_copy(update={"observations": observations})

    moved = replayed.observations.count("turn_started") - recorded.observations.count(
        "turn_started"
    )
    if moved == 1:
        hooks = [
            action.action_id
            for action in transition.actions
            if isinstance(action, RustPreAgentTurnHookAction)
        ]
        started = {"turn_started"}
        if hooks and without(recorded, started) == without(replayed, started):
            return hooks
        return None

    answers_a_started_hook = (
        isinstance(command, RustHookCompletedEvent | RustHookFailedEvent)
        and command.action_id in hooks_started_on_replay
    )
    abandons_a_started_hook = any(
        isinstance(observation, RustActionAbandonedObservation)
        and observation.action_id in hooks_started_on_replay
        for observation in transition.observations
    )
    ends_the_hold = (moved == -1 and answers_a_started_hook) or (
        moved == 0 and abandons_a_started_hook
    )

    def settled(shape: TransitionShapeV1) -> int:
        return sum(kind in _HELD_INPUT_SETTLED for kind in shape.observations)

    # An earlier Core reported no settling; this one reports at most one.
    settling_is_new = settled(recorded) == 0 and settled(replayed) <= 1
    ignored = {"turn_started", *_HELD_INPUT_SETTLED}
    if (
        ends_the_hold
        and settling_is_new
        and without(recorded, ignored) == without(replayed, ignored)
    ):
        return []
    return None


def _transition_matches_recorded_decision(
    transition: RustSessionTransition,
    payload: CoreInputPayloadV1,
    durable_actions: list[RuntimeActionV1],
    performed_after: Sequence[str],
    hooks_started_on_replay: set[str],
) -> bool:
    """Whether replay reached the recorded decision, whatever it reported about it.

    The digests also cover what Core reports beside a decision: the text of a
    tool result it composed, or the size it measured. A Core release can change
    either without changing the decision, and the journal would then never open
    again. The decision is the shape -- the turn state, each directive and each
    observation -- together with the Actions it dispatched. Every Action the
    Runtime performed after this input must be one the transition holds, and one
    it dispatched must carry the request recorded for it, or recovery would
    perform a second Action in its place. A kept Action was dispatched, and
    checked, by an earlier record. ``hooks_started_on_replay`` gains the
    `pre_agent_turn` Hooks of an accepted record whose request now reports
    the Turn's start.
    """
    recorded = payload.transition_shape
    if recorded is None:
        return False
    started_hooks = _turn_start_move(
        recorded, transition, payload.input.command, hooks_started_on_replay
    )
    if started_hooks is None:
        return False
    dispatched = {action.action_id: action for action in transition.actions}
    held = dispatched.keys() | _kept_action_ids(transition)
    if any(action_id not in held for action_id in performed_after):
        return False
    performed = {action.action_id: action for action in durable_actions}
    for action_id, action in dispatched.items():
        durable = performed.get(action_id)
        # An Action never recorded was never performed, so recovery can still
        # perform whichever one Core asks for now.
        if durable is None:
            continue
        if durable.request_pruned or not isinstance(durable.request, dict):
            return False
        replayed = action.model_dump(mode="json", by_alias=True, exclude_none=True)
        if _action_replay_identity(replayed) != _action_replay_identity(
            durable.request
        ):
            return False
    hooks_started_on_replay.update(started_hooks)
    return True


# TODO: find the integration groups from a structured source, not a name
# prefix. Nothing stored marks a group as an MCP server's or a connector's. A
# connector group could carry Core's connector tool-group metadata, which the
# Runtime does not set yet; an MCP group needs a tool-group metadata kind Core
# does not define, or a Runtime state field listing the groups it owns. Either
# would mark sessions stored from then on only, so this prefix stays for
# sessions stored before.
_INTEGRATION_GROUP_PREFIXES = ("mcp_", "connector_")


def _with_dropped_integration_tools_restricted(
    capabilities: RustHarnessCapabilitySet, current: RustHarnessCapabilitySet
) -> RustHarnessCapabilitySet:
    """``capabilities`` with the tools Core now refuses restricted to objects.

    An earlier release could store a tool an MCP server or a connector listed
    with an input schema whose type is not ``object``, which the Runtime now
    leaves out and Core refuses to restore. Those tools sit in the groups the
    Runtime names ``mcp_`` and ``connector_``. One that ``current`` still
    registers with such a schema is a direct registration and keeps Core's
    error.

    Replay keeps the tool rather than leaving it out: the journal may hold a
    call to it. A tool call's arguments are an object, and the restricted
    schema accepts the same objects, so the call replays as it ran, where a
    tool left out would fail the program differently and the replay would
    diverge. Recovery then applies ``current``, which no longer lists the
    tool.
    """
    registered = {
        (group.name, tool.name)
        for group in current.tool_groups
        for tool in group.tools
        if type_is_not_object(tool.input_schema)
    }

    def dropped(group_name: str, tool: RustProvidedToolDefinition) -> bool:
        return (
            group_name.startswith(_INTEGRATION_GROUP_PREFIXES)
            and type_is_not_object(tool.input_schema)
            and (group_name, tool.name) not in registered
        )

    if not any(
        dropped(group.name, tool)
        for group in capabilities.tool_groups
        for tool in group.tools
    ):
        return capabilities
    groups = [
        group.model_copy(
            update={
                "tools": [
                    tool.model_copy(
                        update={"input_schema": taking_objects_only(tool.input_schema)}
                    )
                    if dropped(group.name, tool)
                    else tool
                    for tool in group.tools
                ]
            }
        )
        for group in capabilities.tool_groups
    ]
    return capabilities.model_copy(update={"tool_groups": groups})


def _with_dropped_integration_tools_restricted_in_input(
    harness_input: RustHarnessInput, current: RustHarnessCapabilitySet
) -> RustHarnessInput:
    """A journalled reconfigure as replay applies it: see ``_with_dropped_integration_tools_restricted``."""
    command = harness_input.command
    if not isinstance(command, RustReconfigureEvent):
        return harness_input
    changes = [
        change.model_copy(
            update={
                "value": _with_dropped_integration_tools_restricted(
                    change.value, current
                )
            }
        )
        if isinstance(change, RustCapabilitiesChange)
        else change
        for change in command.changes
    ]
    if changes == command.changes:
        return harness_input
    return harness_input.model_copy(
        update={"command": command.model_copy(update={"changes": changes})}
    )


def _actions_performed_after_each_core_input(
    journal: Sequence[JournalRecordV1],
) -> dict[int, tuple[str, ...]]:
    """The Actions the Runtime recorded performing after each journalled Core input.

    Each is recorded before the next input applies, so the transition it follows
    still holds it: that transition dispatched it, or keeps it from an earlier
    one when a parallel result arrived first.
    """
    performed: dict[int, list[str]] = {}
    current: int | None = None
    for record in journal:
        if isinstance(record, CoreInputRecordV1):
            current = record.sequence
        elif isinstance(record, ActionIntentRecordV1) and current is not None:
            performed.setdefault(current, []).append(record.payload.action_id)
    return {sequence: tuple(ids) for sequence, ids in performed.items()}


def _kept_action_ids(transition: RustSessionTransition) -> set[str]:
    if not isinstance(transition.next, RustActionsNextAction):
        return set()
    return {
        directive.action_id
        for directive in transition.next.directives
        if isinstance(directive, RustKeepActionDirective)
    }


def _legacy_transition_sha256(  # noqa: PLR0911 - one return per legacy transition shape
    transition: RustSessionTransition, durable_actions: list[RuntimeActionV1]
) -> str | None:
    value = _digest_value(transition)
    next_action = value.get("next")
    if not isinstance(next_action, dict) or next_action.get("type") != "actions":
        return None
    directives = next_action.get("directives")
    if not isinstance(directives, list):
        return None
    durable_by_id = {action.action_id: action for action in durable_actions}
    current_by_id = {
        action.action_id: action
        for action in transition.actions
        if isinstance(action, RustLLMCallAction)
    }
    replaced = False
    for directive in directives:
        if not isinstance(directive, dict):
            continue
        action = directive.get("action")
        if not isinstance(action, dict) or action.get("type") != "llm_call":
            continue
        action_id = action.get("action_id")
        if not isinstance(action_id, str):
            return None
        current = current_by_id.get(action_id)
        durable = durable_by_id.get(action_id)
        if current is None or durable is None or durable.kind != "completion":
            return None
        try:
            recorded = RustLLMCallAction.model_validate(durable.request)
        except ValueError:
            return None
        if _action_replay_identity(
            current.model_dump(mode="json", by_alias=True)
        ) != _action_replay_identity(recorded.model_dump(mode="json", by_alias=True)):
            return None
        directive["action"] = cast(
            JsonValue, recorded.model_dump(mode="json", by_alias=True)
        )
        replaced = True
    return sha256_json(value) if replaced else None


def _action_replay_identity(action: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """An Action as replay compares it: without what a replayed Core recomputes."""
    value = dict(action)
    if value.get("type") == "llm_call":
        _normalize_llm_action_for_replay(value)
    # The Runtime journals a request without the program call that made it, as
    # did builds whose Core predates the field. The parent only places the call's
    # span, so the same call with or without it is the same request.
    value.pop("parent_call_id", None)
    # Journals recorded before Core measured a tool call hold its post-tool
    # hook request without the duration. Replay measures it again from the
    # recorded Host times, so the request is the same with or without it.
    if value.get("hook") == "post_tool_call" and isinstance(
        hook_input := value.get("input"), dict
    ):
        value["input"] = {
            key: item for key, item in hook_input.items() if key != "duration_ms"
        }
    if value.get("hook") in {"post_llm_call", "post_agent_turn"}:
        _drop_hook_context(value)
    return value


def _drop_hook_context(action: dict[str, Any]) -> None:
    """Leave a post-LLM or post-agent-turn hook's context usage out of what
    replay compares.

    Core measures it again on replay, under the model facts in force then, which
    a reopened session may have changed, and journals recorded before Core
    measured it lack the field.
    """
    hook_input = action.get("input")
    if isinstance(hook_input, dict):
        action["input"] = {
            key: item for key, item in hook_input.items() if key != "context"
        }


def _normalize_llm_action_for_replay(action: dict[str, JsonValue]) -> None:
    # The model input says what the Core still owes the Runtime's model cache, which a
    # replayed Core recomputes against an empty one. ADR 0002 lets it send a full
    # replacement where the live Core sent an increment, so replay cannot compare it.
    action.pop("max_iterations", None)
    action.pop("model_input", None)
    _drop_compaction_request_kind(action)


def _drop_compaction_request_kind(action: dict[str, JsonValue]) -> None:
    # A compaction's request kind shapes how the Runtime sends it, like the model
    # input. Journals recorded before Core named it carry none, and their retry
    # after an invalid summary resent the in-context request where Core now
    # sends the standalone one; the recorded result replays the same either way.
    action.pop("request", None)


def _normalize_llm_action_for_replay_with_model_input(
    action: dict[str, JsonValue],
) -> None:
    action.pop("max_iterations", None)
    _drop_compaction_request_kind(action)
    model_input = action.get("model_input")
    if not isinstance(model_input, dict):
        return
    messages = model_input.get("messages")
    if isinstance(messages, dict) and messages.get("type") == "replace":
        values = messages.get("messages")
        if (
            isinstance(values, list)
            and values
            and isinstance(values[0], dict)
            and values[0].get("role") == "system"
        ):
            values[0].pop("content", None)
    tool_catalog = model_input.get("tool_catalog")
    if isinstance(tool_catalog, dict) and tool_catalog.get("type") == "replace":
        tool_catalog.pop("tools", None)


def _release_settled_actions(
    runtime: RuntimeStateV3, core_action_ids: frozenset[str]
) -> RuntimeStateV3:
    """Drop the settled Actions recovery can no longer reach, with their provider operations.

    Every publication serializes the whole ledger, so an entry kept per Action
    ever run makes each publication cost more than the last for the life of the
    Session, and the cost lands at every idle point. An entry is kept while some
    reader can still name it:

    - An Action still pending or running is unfinished work.
    - An Action Core holds (``core_action_ids``) can still be named by Core.
      Recovery rehydrates every ``RustKeepActionDirective`` from its stored
      request (``_start_transition_actions``), and ``_resolve_action`` answers a
      redelivered Action from its stored result instead of running it again.
      After this generation the journal restarts empty, so the only Actions a
      replayed Core can name are the ones it holds now plus ones dispatched
      later, whose intents are journalled afresh.
    - A settled tool Action whose result Core has not committed yet, which
      ``write_generation`` adds to ``core_action_ids`` from its
      ``unprojected_action_ids``: the projection shows its ``approval`` when Core
      commits the result, which can come after a post-tool hook, a saved large
      output or the rest of a program, and a crash before then must find the
      record here.
    - A dispatched process start (``prepared_process_start``). A start settles
      as soon as its process runs, but a terminal snapshot for a process not yet
      recorded is resolved from this descriptor (``_commit_terminal_snapshot``).
      These are kept for the life of the Session: one per background process,
      bounded by the processes the Session starts, not by its turns.
    - A kind outside ``_RELEASABLE_ACTION_KINDS``, which no one has audited for
      read-back yet.

    Ledger settlement alone is not enough, and quiescence does not imply Core is
    idle. ``_record_action_result`` journals a result and releases the lock
    before ``_drive`` hands it to Core, and on the notification path
    (``deliver_notification``) no command receipt is reserved across the turn,
    so in that gap the ledger is quiescent while Core still holds the Action. A
    capacity-triggered ``_compact_store_sync(allow_recoverable=True)`` publishes
    a generation in exactly that window; the Action is named in
    ``core_action_ids`` throughout, so it is kept. The same holds for a process
    result whose write ``_retry_process_action_result`` is retrying: Core has not
    seen that result yet.

    Core names a tool Action after the model's call ID, which a provider can
    reuse in a later turn. A later Action whose ID was released runs as new work;
    one whose ID is still in the ledger, because no publication came between the
    two or because the entry is kept, is answered from the stored outcome.
    Nothing the Runtime derives from that ID can collide with a later call:
    callback IDs carry a random suffix, a child session is named after its
    spawn's admission, a saved output's file after its content, and a public
    history effect entry is suffixed once an earlier run has settled under it.
    Nothing else reads a settled entry back:
    ``_validate_process_relationships`` skips a process whose start Action is
    absent, the Host's process maintenance reads only unsettled Actions, and a
    provider operation is read only by ``quiescent``.

    A spawned child outlives its settled spawn Action, but its dependency is
    materialized into ``children`` when the intent is folded, and nothing reads
    the spawn Action back.
    """
    actions = [
        action
        for action in runtime.actions
        if action.state in {"pending", "running"}
        or action.action_id in core_action_ids
        or action.prepared_process_start is not None
        or action.kind not in _RELEASABLE_ACTION_KINDS
    ]
    if len(actions) == len(runtime.actions):
        return runtime
    retained = {action.action_id for action in actions}
    return runtime.model_copy(
        update={
            "actions": actions,
            "provider_operations": [
                operation
                for operation in runtime.provider_operations
                if operation.operation_id in retained
                or operation.state in {"pending", "running"}
            ],
        }
    )


def _release_settled_callbacks(runtime: RuntimeStateV3) -> RuntimeStateV3:
    """Drop resolved and failed callbacks, keeping the ones still waiting.

    Every reader of the stored callbacks looks at pending ones only: a restart
    closes them, process reservations are restored from them, and
    ``resolve_callback`` accepts a result for a pending one alone, so a settled
    one would only grow the ledger with the Session's length.
    """
    callbacks = [
        callback for callback in runtime.callbacks if callback.state == "pending"
    ]
    if len(callbacks) == len(runtime.callbacks):
        return runtime
    return runtime.model_copy(update={"callbacks": callbacks})


def _discard_provider_operation_results(runtime: RuntimeStateV3) -> RuntimeStateV3:
    """Drop provider operation results, which duplicate the Action's byte for byte.

    ``_apply_journal`` folds one ``ActionResultRecordV1`` into both the Action and
    its provider operation, so the two hold the same payload; at 24 KB replies that
    second copy was 2.15 MB of a 4.44 MB runtime state, and every ``load`` reparses
    all of it. Nothing reads it back — ``quiescent`` consults ``state`` and no other
    caller touches a provider operation — so unlike releasing the operation itself
    this needs no reachability guard.

    The field stays on the model rather than being removed: ``_StoredModel`` forbids
    extras, so generations already carrying a result must still validate.
    """
    operations = [
        operation.model_copy(update={"result": None})
        if operation.result is not None
        else operation
        for operation in runtime.provider_operations
    ]
    if all(
        stripped is original
        for stripped, original in zip(
            operations, runtime.provider_operations, strict=True
        )
    ):
        return runtime
    return runtime.model_copy(update={"provider_operations": operations})


def _discard_model_inputs(runtime: RuntimeStateV3) -> RuntimeStateV3:
    """Drop model inputs from the ledger, including ones an earlier build journalled."""
    actions = [_action_without_model_input(action) for action in runtime.actions]
    if all(
        stripped is original
        for stripped, original in zip(actions, runtime.actions, strict=True)
    ):
        return runtime
    return runtime.model_copy(update={"actions": actions})


def _action_without_model_input(action: RuntimeActionV1) -> RuntimeActionV1:
    if action.kind != "completion" or action.request_pruned:
        return action
    request = _without_model_input(action.request)
    if request is action.request:
        return action
    return action.model_copy(
        update={"request": request, "request_sha256": sha256_json(request)}
    )


# No model cache holds this tool revision, so running a stripped call fails loudly.
_OMITTED_MODEL_INPUT = RustModelInputUpdate(
    messages=RustModelMessageReplace(messages=[]),
    tool_catalog=RustModelToolCatalogKeep(revision=_MAX_SAFE_JSON_INTEGER),
)
_OMITTED_MODEL_INPUT_JSON = cast(
    JsonValue, _OMITTED_MODEL_INPUT.model_dump(mode="json", by_alias=True)
)


def _without_model_input(request: JsonValue) -> JsonValue:
    """A model call's request with an empty model input; other requests unchanged.

    The input copies the whole conversation, which can outgrow the document cap.
    Nothing reads it back: recovery fails an interrupted call, replay ignores it,
    and a restored Runtime resyncs it from Core. Empty, it still loads in older builds.
    """
    if not isinstance(request, dict) or request.get("type") != "llm_call":
        return request
    model_input = request.get("model_input")
    if model_input is None or model_input == _OMITTED_MODEL_INPUT_JSON:
        return request
    return {**request, "model_input": _OMITTED_MODEL_INPUT_JSON}


def _without_model_inputs(
    transition: RustSessionTransition,
) -> RustSessionTransition | None:
    """The transition stripped as ``_without_model_input`` does, or ``None`` if unchanged."""
    if not isinstance(transition.next, RustActionsNextAction):
        return None
    directives = [
        _directive_without_model_input(directive)
        for directive in transition.next.directives
    ]
    if all(
        stripped is original
        for stripped, original in zip(
            directives, transition.next.directives, strict=True
        )
    ):
        return None
    return transition.model_copy(
        update={"next": RustActionsNextAction(directives=directives)}
    )


def _directive_without_model_input(
    directive: RustActionDirective,
) -> RustActionDirective:
    if isinstance(directive, RustKeepActionDirective):
        return directive
    action = directive.action
    if (
        not isinstance(action, RustLLMCallAction)
        or action.model_input == _OMITTED_MODEL_INPUT
    ):
        return directive
    return directive.model_copy(
        update={
            "action": action.model_copy(update={"model_input": _OMITTED_MODEL_INPUT})
        }
    )


def _projection_after(
    projection: ProjectionStateV1,
    record: ProjectionAdvancedRecordV1
    | ProjectionDeltaRecordV1
    | SessionRelocatedRecordV1,
) -> ProjectionStateV1:
    """``projection`` once the journal record that advances it is applied."""
    match record:
        case ProjectionAdvancedRecordV1(payload=payload):
            if payload.watermark < projection.watermark:
                raise ValueError("projection watermark moved backwards")
            return projection.model_copy(
                update={
                    "snapshot_sequence": record.sequence,
                    "watermark": payload.watermark,
                    "snapshot": payload.snapshot,
                }
            )
        case ProjectionDeltaRecordV1(payload=payload):
            if payload.watermark < projection.watermark:
                raise ValueError("projection watermark moved backwards")
            if not payload.delta:
                # A facts-only record. Advancing the sequence past Core
                # inputs not yet projected would hide them from catch-up.
                return projection.model_copy(
                    update={
                        "session_api": _fold_session_api_facts(
                            projection.session_api, payload.session_api
                        )
                    }
                )
            return projection.model_copy(
                update={
                    "snapshot_sequence": record.sequence,
                    "watermark": payload.watermark,
                    "snapshot": apply_projection_delta(
                        projection.snapshot, payload.delta
                    ),
                    "session_api": _fold_session_api_facts(
                        projection.session_api, payload.session_api
                    ),
                }
            )
        case SessionRelocatedRecordV1(payload=payload):
            if payload.watermark < projection.watermark:
                raise ValueError("projection watermark moved backwards")
            if not payload.delta:
                # Moving the projection's sequence past Core inputs it has
                # not projected yet would hide them from replay catch-up.
                return projection
            return projection.model_copy(
                update={
                    "snapshot_sequence": record.sequence,
                    "watermark": payload.watermark,
                    "snapshot": apply_projection_delta(
                        projection.snapshot, payload.delta
                    ),
                }
            )


def _apply_journal(  # noqa: PLR0912, PLR0914, PLR0915 - one branch per journal record
    runtime: RuntimeStateV3,
    projection: ProjectionStateV1,
    records: tuple[JournalRecordV1, ...],
) -> tuple[RuntimeStateV3, ProjectionStateV1]:
    receipts = {item.client_command_id: item for item in runtime.command_receipts}
    actions = {item.action_id: item for item in runtime.actions}
    callbacks = {item.callback_id: item for item in runtime.callbacks}
    provider_operations = {
        item.operation_id: item for item in runtime.provider_operations
    }
    processes = {item.process_id: item for item in runtime.processes}
    submitted_process_notifications = {
        item.process_id: item for item in runtime.submitted_process_notifications
    }
    children = {item.session_id: item for item in runtime.children}
    session_metadata = runtime.session_metadata
    current_projection = projection
    for record in records:
        match record:
            case CommandReservedRecordV1(payload=payload):
                if payload.client_command_id in receipts:
                    raise ValueError("duplicate client command identity")
                receipts[payload.client_command_id] = CommandReceiptV1(
                    client_command_id=payload.client_command_id,
                    method=payload.method,
                    params_sha256=payload.params_sha256,
                    state="reserved",
                    params=dict(payload.params),
                    abandon_on_restart=payload.abandon_on_restart,
                )
            case ReceiptSucceededRecordV1(payload=payload):
                receipt = receipts.get(payload.client_command_id)
                if receipt is None or receipt.state != "reserved":
                    raise ValueError("successful receipt has no unique reservation")
                receipts[payload.client_command_id] = receipt.model_copy(
                    update={
                        "state": "succeeded",
                        "response": payload.response,
                        "params": None,
                    }
                )
            case ReceiptFailedRecordV1(payload=payload):
                receipt = receipts.get(payload.client_command_id)
                if receipt is None or receipt.state != "reserved":
                    raise ValueError("failed receipt has no unique reservation")
                receipts[payload.client_command_id] = receipt.model_copy(
                    update={"state": "failed", "params": None}
                )
            case ActionIntentRecordV1(payload=payload):
                if payload.action_id in actions:
                    raise ValueError("duplicate action identity")
                actions[payload.action_id] = RuntimeActionV1(
                    action_id=payload.action_id,
                    kind=payload.kind,
                    state="pending",
                    request_sha256=payload.request_sha256,
                    request=payload.request,
                    lease_id=payload.lease_id,
                    recovery_mode=payload.recovery_mode,
                )
                if payload.kind == "completion":
                    provider_operations[payload.action_id] = ProviderOperationV1(
                        operation_id=payload.action_id,
                        provider="configured",
                        state="running",
                        request_sha256=payload.request_sha256,
                        recovery_mode=cast(
                            Literal["reconnect_or_fail", "idempotent_retry", "fail"],
                            payload.recovery_mode,
                        ),
                        idempotency_key=payload.lease_id,
                    )
                action_name = _action_name(payload.request)
                if payload.kind == "child" and action_name in {
                    "agents.spawn",
                    # Deprecated: pre-rename spelling of `agents.spawn`, kept
                    # only for sessions persisted before the rename.
                    "subagent.spawn",
                }:
                    children[payload.action_id] = ChildDependencyV1(
                        session_id=payload.action_id, stateful=True, state="running"
                    )
            case ActionResultRecordV1(payload=payload):
                action = actions.get(payload.action_id)
                if action is None or action.state not in {"pending", "running"}:
                    raise ValueError("action result has no pending intent")
                actions[payload.action_id] = action.model_copy(
                    update={
                        "state": payload.state,
                        "result": payload.result,
                        "approval": payload.approval,
                    }
                )
                if provider := provider_operations.get(payload.action_id):
                    # Only the state is worth keeping. The result here was a verbatim
                    # second copy of the Action's, and nothing reads it: `quiescent`
                    # consults `state`, and no other caller in the workspace touches a
                    # provider operation at all. At 24 KB replies the duplicate was
                    # half of a 4.44 MB runtime state that every load reparses.
                    provider_operations[payload.action_id] = provider.model_copy(
                        update={"state": payload.state}
                    )
                if child := children.get(payload.action_id):
                    children[payload.action_id] = child.model_copy(
                        update={
                            "state": (
                                "failed" if payload.state == "failed" else "completed"
                            )
                        }
                    )
            case ProcessOperationDispatchedRecordV1(payload=payload):
                action = actions.get(payload.action_id)
                if (
                    action is None
                    or action.kind != "process"
                    or action.state != "pending"
                ):
                    raise ValueError("process dispatch has no pending process Action")
                operation = _action_name(action.request)
                if operation not in {"process.start", "process.write", "process.stop"}:
                    raise ValueError(
                        "read-only process Action cannot have a dispatch marker"
                    )
                if (operation == "process.start") != (
                    payload.prepared_start is not None
                ):
                    raise ValueError(
                        "process start dispatch descriptor is missing or unexpected"
                    )
                if payload.prepared_start is not None:
                    prepared = payload.prepared_start
                    if (
                        prepared.start_action_id != action.action_id
                        or prepared.start_call_id != _action_call_id(action.request)
                        or prepared.manager_instance_id != payload.manager_instance_id
                    ):
                        raise ValueError(
                            "prepared process start disagrees with its Action"
                        )
                actions[payload.action_id] = action.model_copy(
                    update={
                        "state": "running",
                        "process_manager_instance_id": payload.manager_instance_id,
                        "process_request_sha256": payload.request_sha256,
                        "prepared_process_start": payload.prepared_start,
                    }
                )
            case ProcessStateChangedRecordV1(payload=payload):
                _apply_process_state(processes, payload.process)
            case ProcessNotificationSubmittedRecordV1(payload=payload):
                process = processes.get(payload.process_id)
                if process is None or process.status == "running":
                    raise ValueError("process notification has no terminal process")
                expected_id = _process_notification_id(payload.process_id)
                if payload.notification_id != expected_id:
                    raise ValueError("process notification has an invalid identity")
                existing = submitted_process_notifications.get(payload.process_id)
                if (
                    existing is not None
                    and existing.notification_id != payload.notification_id
                ):
                    raise ValueError("conflicting process notification acknowledgement")
                submitted_process_notifications[payload.process_id] = (
                    SubmittedProcessNotificationV1(
                        process_id=payload.process_id,
                        notification_id=payload.notification_id,
                    )
                )
            case CallbackRegisteredRecordV1(payload=payload):
                if payload.callback_id in callbacks:
                    raise ValueError("duplicate callback identity")
                callbacks[payload.callback_id] = RuntimeCallbackV1(
                    callback_id=payload.callback_id,
                    kind=payload.kind,
                    state="pending",
                    routing=payload.routing,
                )
            case CallbackResolvedRecordV1(payload=payload):
                callback = callbacks.get(payload.callback_id)
                if callback is None:
                    raise ValueError("callback result has no registration")
                if callback.state != "pending":
                    # The first result settled the callback and a later one changes
                    # nothing. Rejecting it would leave the session unloadable.
                    continue
                callbacks[payload.callback_id] = callback.model_copy(
                    update={"state": payload.state, "result": payload.result}
                )
            case ProjectionAdvancedRecordV1() | ProjectionDeltaRecordV1():
                current_projection = _projection_after(current_projection, record)
            case SessionRelocatedRecordV1(payload=payload):
                current_projection = _projection_after(current_projection, record)
                session_metadata = payload.metadata
                runtime = runtime.model_copy(
                    update={"plugin_lock": payload.plugin_lock}
                )
            case CoreInputRecordV1(payload=payload):
                # Core forgets a process notification ID once it delivers the
                # notification, so the journalled Core input is what marks the
                # notification submitted. A failed or interrupted acknowledgement
                # write must not let a retry submit it again.
                command = payload.input.command
                if not isinstance(command, RustNotificationEvent):
                    continue
                source = command.notification.source
                if not isinstance(source, RustBackgroundProcessNotificationSource):
                    continue
                process = processes.get(source.process_id)
                if (
                    process is None
                    or process.status != source.status
                    or command.notification.id
                    != _process_notification_id(source.process_id)
                ):
                    continue
                submitted_process_notifications.setdefault(
                    source.process_id,
                    SubmittedProcessNotificationV1(
                        process_id=source.process_id,
                        notification_id=command.notification.id,
                    ),
                )
    sequence = records[-1].sequence if records else runtime.snapshot_sequence
    effective_actions = sorted(actions.values(), key=lambda item: item.action_id)
    effective_processes = sorted(processes.values(), key=lambda item: item.process_id)
    _validate_process_relationships(
        runtime.session_id, effective_actions, effective_processes
    )
    return (
        runtime.model_copy(
            update={
                "snapshot_sequence": sequence,
                "session_metadata": session_metadata,
                "command_receipts": sorted(
                    receipts.values(), key=lambda item: item.client_command_id
                ),
                "actions": effective_actions,
                "callbacks": sorted(
                    callbacks.values(), key=lambda item: item.callback_id
                ),
                "provider_operations": sorted(
                    provider_operations.values(), key=lambda item: item.operation_id
                ),
                "processes": effective_processes,
                "submitted_process_notifications": sorted(
                    submitted_process_notifications.values(),
                    key=lambda item: item.process_id,
                ),
                "children": sorted(children.values(), key=lambda item: item.session_id),
            }
        ),
        current_projection,
    )


def _action_name(request: JsonValue) -> str | None:
    if not isinstance(request, dict):
        return None
    call = request.get("call")
    if not isinstance(call, dict):
        return None
    name = call.get("name")
    return name if isinstance(name, str) else None


_UNSETTLED_COMMAND_DESCRIPTIONS = {
    "turn/start": "a turn is still running",
    "parent/turn/start": "a turn is still running",
    "turn/steer": "a message sent during the turn is still being delivered",
    "turn/queue/steer": "a message sent during the turn is still being delivered",
    "turn/context": "context added to the turn is still being delivered",
    "session/context/inject": "context added to the session is still being delivered",
    "app_server/session/compact": "the conversation is still being compacted",
}
_UNSETTLED_TOOL_DESCRIPTIONS = {
    "self.wait": "the agent is still waiting for a subagent or a background process",
    "self.sleep": "the agent is still pausing between checks",
}
_PENDING_CALLBACK_DESCRIPTIONS = {
    "approval": "a tool call is waiting for approval",
    "user_input": "a question is waiting for an answer",
}
_QUOTED_NAME_MAX_LENGTH = 32


def _describe_reserved_command(method: str) -> str:
    return _UNSETTLED_COMMAND_DESCRIPTIONS.get(method, "a request is still running")


def _describe_unsettled_action(action: RuntimeActionV1) -> str:  # noqa: PLR0911 - one return per Action kind
    match action.kind:
        case "child":
            return _describe_subagent_call(action.request)
        case "tool":
            name = _action_name(action.request)
            if name is None:
                return "a tool call is still running"
            return _UNSETTLED_TOOL_DESCRIPTIONS.get(
                name, f"the tool {_shortened(name)} is still running"
            )
        case "completion":
            return "a model call is still running"
        case "hook":
            return "a hook is still running"
        case "filesystem":
            return "a file operation is still running"
        case "callback":
            return "a callback is still running"
        case "process":
            return "a background process operation is still running"
        case _:
            assert_never(action.kind)


def _describe_pending_callback(kind: str) -> str:
    return _PENDING_CALLBACK_DESCRIPTIONS.get(
        kind, "a request is waiting for an answer"
    )


def _describe_running_child(spawn: RuntimeActionV1 | None) -> str:
    if spawn is None:
        return "a subagent is still starting"
    return _describe_subagent_call(spawn.request)


def _describe_subagent_call(request: JsonValue) -> str:
    """Name the subagent a call addresses, as the agent passed it to the tool."""
    agent = _subagent_argument(request)
    subagent = (
        f"the subagent {_shortened(agent)}" if agent is not None else "a subagent"
    )
    match _action_name(request):
        case "agents.spawn" | "subagent.spawn":
            return f"{subagent} is still starting"
        case "agents.send_message":
            return f"a message to {subagent} is still being delivered"
        case "agents.interrupt":
            return f"{subagent} is still being interrupted"
        case _:
            return "a subagent operation is still running"


def _subagent_argument(request: JsonValue) -> str | None:
    if not isinstance(request, dict):
        return None
    call = request.get("call")
    if not isinstance(call, dict):
        return None
    arguments = call.get("arguments")
    if not isinstance(arguments, dict):
        return None
    for key in ("name", "agent_path"):
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _quoted_command(command: str) -> str:
    first_line = command.strip().splitlines()[0] if command.strip() else command
    return f"`{_shortened(first_line)}`"


def _shortened(text: str) -> str:
    if len(text) <= _QUOTED_NAME_MAX_LENGTH:
        return text
    return f"{text[: _QUOTED_NAME_MAX_LENGTH - 3]}..."


def _action_call_id(request: JsonValue) -> str | None:
    if not isinstance(request, dict):
        return None
    call_id = request.get("call_id")
    return call_id if isinstance(call_id, str) else None


def _validate_process_relationships(
    session_id: str,
    actions: Iterable[RuntimeActionV1],
    processes: Iterable[ManagedProcessV1],
) -> None:
    actions_by_id = {action.action_id: action for action in actions}
    for action in actions_by_id.values():
        prepared = action.prepared_process_start
        if prepared is None:
            continue
        if prepared.process_id != expected_process_id(
            session_id, prepared.start_action_id, prepared.start_call_id
        ):
            raise ValueError("prepared process start has an invalid process ID")

    for process in processes:
        if process.process_id != expected_process_id(
            session_id, process.start_action_id, process.start_call_id
        ):
            raise ValueError("process has an invalid process ID")
        action = actions_by_id.get(process.start_action_id)
        if action is None:
            continue
        prepared = action.prepared_process_start
        if action.kind != "process" or _action_name(action.request) != "process.start":
            raise ValueError("process start Action has an invalid operation")
        if prepared is None:
            raise ValueError("process has no prepared start descriptor")
        if (
            process.process_id,
            process.start_action_id,
            process.start_call_id,
            process.manager_instance_id,
            process.command,
            process.cwd,
            process.command_environment,
            process.created_at,
        ) != (
            prepared.process_id,
            prepared.start_action_id,
            prepared.start_call_id,
            prepared.manager_instance_id,
            prepared.command,
            prepared.cwd,
            prepared.command_environment,
            prepared.created_at,
        ):
            raise ValueError("process disagrees with its prepared start descriptor")


def _apply_process_state(
    processes: dict[str, ManagedProcessV1], process: ManagedProcessV1
) -> None:
    existing = processes.get(process.process_id)
    if existing is None:
        if any(
            candidate.start_action_id == process.start_action_id
            for candidate in processes.values()
        ):
            raise ValueError("process start Action belongs to another process")
        processes[process.process_id] = process
        return
    if existing == process:
        return
    if existing.status != "running" or process.status == "running":
        raise ValueError("process terminal state cannot change")
    immutable_fields = {
        "process_id",
        "start_action_id",
        "start_call_id",
        "manager_instance_id",
        "command",
        "cwd",
        "command_environment",
        "pty_backend",
        "start_outcome",
        "start_failure_stage",
        "created_at",
        "started_at",
    }
    if any(
        getattr(existing, name) != getattr(process, name) for name in immutable_fields
    ):
        raise ValueError("process terminal state changes launch identity")
    processes[process.process_id] = process


def _process_notification_id(process_id: str) -> str:
    return f"background-process:{process_id}:terminal"


_ADVANCED_RECORD_TYPE = "projection_advanced"
_TAIL_UNSAFE_MARKERS = (b'"type":"projection_advanced"', b'"op":"set_history_entries"')
_ID_EDIT_MARKERS = (b'"op":"replace_entry"', b'"op":"remove_entry"')


def _edits_entries_by_id(records: Iterable[JournalRecordV1]) -> bool:
    return any(
        isinstance(record, ProjectionDeltaRecordV1 | SessionRelocatedRecordV1)
        and any(
            isinstance(op, ReplaceEntryOp | RemoveEntryOp)
            for op in record.payload.delta
        )
        for record in records
    )


def _scan_journal(
    journal_path: Path, *marker_groups: tuple[bytes, ...], first_decides: bool = False
) -> tuple[bool, ...]:
    """Whether a recovery journal holds a spelling of each group of markers.

    It is a scan for bytes: a record that merely quotes a marker only costs the
    work the marker asks for. A journal that cannot be read holds them all. With
    ``first_decides``, the scan ends once the first group is found.
    """
    found = [False] * len(marker_groups)
    overlap = max(len(marker) for group in marker_groups for marker in group)
    try:
        with journal_path.open("rb") as journal:
            held = b""
            while block := journal.read(1 << 20):
                held += block
                for index, group in enumerate(marker_groups):
                    found[index] = found[index] or any(
                        marker in held for marker in group
                    )
                if all(found) or (first_decides and found[0]):
                    break
                held = held[-overlap:]
    except OSError:
        return (True,) * len(marker_groups)
    return tuple(found)


_PROJECTION_RECORD_TYPES = frozenset({"projection_delta", "session_relocated"})
_RECORD_HEADER = b',"previous_record_sha256":'


class _NeedsWholeLoad(Exception):
    """A journal only a load of the whole session can apply, or one that looks damaged."""


def _checked_journal_lines(
    lines: Iterable[bytes], first_sequence: int
) -> Iterator[tuple[bytes, str]]:
    """The records of a recovery journal with their types, each checked as
    ``_read_journal`` checks it (a record of a type this build knows, its digest,
    its sequence and the chain), without parsing its payload.
    """
    expected_sequence = first_sequence
    previous_digest: str | None = None
    for line in lines:
        if not line.endswith(b"\n"):
            # Only the last line of a file can lack its end: a torn final write.
            return
        raw = line[:-1]
        start = raw.rfind(_RECORD_HEADER)
        digest = _journal_record_digest(raw)
        if start < 0 or digest is None:
            raise _NeedsWholeLoad
        try:
            header = json.loads(b"{" + raw[start + 1 :])
        except ValueError as exc:
            raise _NeedsWholeLoad from exc
        if (
            not isinstance(header, dict)
            or not isinstance(header.get("type"), str)
            or header["type"] not in _PAYLOAD_TYPES
            or header.get("sequence") != expected_sequence
            or header.get("previous_record_sha256") != previous_digest
        ):
            raise _NeedsWholeLoad
        yield raw, header["type"]
        expected_sequence += 1
        previous_digest = digest


def _read_projection_journal(
    path: Path, first_sequence: int
) -> tuple[ProjectionDeltaRecordV1 | SessionRelocatedRecordV1, ...] | None:
    """The records of a recovery journal that change the projection, without
    parsing the others or holding the journal.

    None when the journal holds a record only a whole load can apply, or looks
    damaged: the caller then loads in full, which says what is wrong.
    """
    _reject_symlink(path)
    records: list[ProjectionDeltaRecordV1 | SessionRelocatedRecordV1] = []
    context = {_UNREADABLE_SPARSE_HISTORY_KEY: set[str]()}
    try:
        with path.open("rb") as journal:
            if os.fstat(journal.fileno()).st_size > _MAX_DOCUMENT_BYTES:
                return None
            for raw, record_type in _checked_journal_lines(journal, first_sequence):
                if record_type == _ADVANCED_RECORD_TYPE:
                    return None
                if record_type not in _PROJECTION_RECORD_TYPES:
                    continue
                record = _JOURNAL_RECORD_ADAPTER.validate_json(raw, context=context)
                if not isinstance(
                    record, ProjectionDeltaRecordV1 | SessionRelocatedRecordV1
                ):
                    return None
                records.append(record)
    except (_NeedsWholeLoad, ValueError):
        return None
    return tuple(records)


def _read_journal(
    path: Path, first_sequence: int, unreadable_sparse_history: set[str]
) -> tuple[JournalRecordV1, ...]:
    _reject_symlink(path)
    data = path.read_bytes()
    if len(data) > _MAX_DOCUMENT_BYTES:
        raise ValueError("recovery journal is too large")
    lines = data.splitlines(keepends=True)
    records: list[JournalRecordV1] = []
    expected_sequence = first_sequence
    previous_digest: str | None = None
    for index, line in enumerate(lines):
        if not line.endswith(b"\n"):
            if index == len(lines) - 1:
                break
            raise ValueError("recovery journal has an unterminated interior record")
        raw = line[:-1]
        try:
            record = _JOURNAL_RECORD_ADAPTER.validate_json(
                raw, context={_UNREADABLE_SPARSE_HISTORY_KEY: unreadable_sparse_history}
            )
        except Exception as exc:
            raise ValueError(
                f"invalid recovery journal record {expected_sequence}"
            ) from exc
        if record.record_sha256 != _journal_record_digest(raw):
            raise ValueError("recovery journal record digest mismatch")
        if record.sequence != expected_sequence:
            raise ValueError("recovery journal sequence gap")
        if record.previous_record_sha256 != previous_digest:
            raise ValueError("recovery journal digest chain mismatch")
        records.append(record)
        expected_sequence += 1
        previous_digest = record.record_sha256
    return tuple(records)


def _journal_record_digest(raw: bytes) -> str | None:
    start = raw.rfind(_JOURNAL_RECORD_DIGEST_FIELD)
    if start < 0:
        return None
    digest_start = start + len(_JOURNAL_RECORD_DIGEST_FIELD)
    digest_end = digest_start + _SHA256_HEX_LENGTH
    if raw[digest_end : digest_end + 1] != b'"':
        return None
    stored = raw[digest_start:digest_end].decode("ascii", errors="replace")
    if _sha256(raw[:start] + raw[digest_end + 1 :]) != stored:
        return None
    return stored


def _journal_record_bytes(payload: bytes, header: dict[str, JsonValue]) -> bytes:
    # "payload" sorts before every header key, so this is the canonical form of
    # the whole record without canonicalizing the payload a second time.
    return b'{"payload":' + payload + b"," + canonical_json(header)[1:]


def _append_journal_record(path: Path, data: bytes, *, protected_bytes: int = 0) -> int:
    _reject_symlink(path)
    if len(data) + protected_bytes > _MAX_DOCUMENT_BYTES:
        raise JournalRecordExceedsPageError(
            "recovery journal record exceeds page capacity"
        )
    with path.open("r+b", buffering=0) as file:
        file.seek(0, os.SEEK_END)
        size = file.tell()
        if size:
            file.seek(-1, os.SEEK_END)
            if file.read(1) != b"\n":
                file.seek(0)
                valid_size = file.read().rfind(b"\n") + 1
                file.truncate(valid_size)
        start = file.seek(0, os.SEEK_END)
        if start + len(data) + protected_bytes > _MAX_DOCUMENT_BYTES:
            raise HarnessStoreCapacityError("recovery journal is at capacity")
        try:
            _write_all(file, data)
            os.fsync(file.fileno())
        except OSError:
            # Drop the failed record so a later append rewrites and syncs those
            # bytes itself: a later fsync says nothing about this one's data.
            with suppress(OSError):
                file.truncate(start)
            raise
    return len(data)


def _write_all(file: io.FileIO, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = file.write(view)
        if not written:
            raise OSError("recovery journal write made no progress")
        view = view[written:]


def _unrecorded_baselines(
    stored: StoredSession,
    *,
    capabilities: RustHarnessCapabilitySet | None,
    settings: RustHarnessSettings | None,
    plugins: list[RustPluginContextDefinition] | None,
    system_instructions: str | None,
) -> dict[str, Any]:
    """The baselines a generation's first Core input has to carry itself.

    The generation is folded at every idle point, so its first input arrives
    about once a turn, and the configuration the generation records is then
    nearly always still in force. Repeating it would rewrite the whole tool
    catalog on every turn. A store an older reader may still open keeps every
    baseline, because that reader would replay a missing one under whatever
    configuration it was started with.
    """
    baselines: dict[str, Any] = {
        "checkpoint_capabilities": capabilities,
        "checkpoint_settings": settings,
        "checkpoint_plugins": plugins,
        "checkpoint_system_instructions": system_instructions,
    }
    if stored.store_format_minor < _GENERATION_BASELINE_MINOR:
        return baselines
    recorded = stored.runtime_state
    for field, value in (
        ("checkpoint_capabilities", recorded.core_capabilities),
        ("checkpoint_settings", recorded.core_settings),
        ("checkpoint_plugins", recorded.core_plugins),
        ("checkpoint_system_instructions", recorded.core_system_instructions),
    ):
        if baselines[field] == value:
            baselines[field] = None
    return baselines


def _write_generation_record(
    directory: Path, name: str, value: JsonValue, chunks: tuple[str, ...] | None = None
) -> StoredFileV1:
    data = _write_document(directory / name, value)
    return StoredFileV1(path=name, sha256=_sha256(data), chunks=chunks)


def _attach_pooled_value(document: JsonValue, key: str, items: list[JsonValue]) -> None:
    if not isinstance(document, dict) or document.get(key) is not None:
        raise ValueError("pooled document envelope must hold an empty field")
    if len(items) != 1:
        raise ValueError("a pooled value restores from exactly one item")
    document[key] = items[0]


def _detach_transcript(
    document: dict[str, JsonValue], path: tuple[str, ...]
) -> tuple[dict[str, JsonValue], list[JsonValue] | None]:
    """Split a document into its envelope and the transcript list at ``path``.

    Only the nodes along ``path`` are copied, so the caller's document keeps its
    own transcript and nothing else is duplicated. A document that does not
    present the path is returned whole and stored monolithically: an unfamiliar
    shape should cost the pool's savings, not the ability to publish.
    """
    nodes: list[dict[str, JsonValue]] = [document]
    for key in path[:-1]:
        node = nodes[-1].get(key)
        if not isinstance(node, dict):
            return document, None
        nodes.append(node)
    items = nodes[-1].get(path[-1])
    if not isinstance(items, list):
        return document, None
    envelope = dict(nodes[-1])
    envelope[path[-1]] = []
    for node, key in zip(reversed(nodes[:-1]), reversed(path[:-1]), strict=True):
        parent = dict(node)
        parent[key] = envelope
        envelope = parent
    return envelope, items


def _detach_projection_history(
    projection_state: ProjectionStateV1,
) -> tuple[dict[str, JsonValue], list[JsonValue] | HistoryEntries]:
    """Split the projection into its envelope and its history, without dumping the history.

    Dumping the whole model would re-serialise every entry on every publication, which
    costs the length of the session per turn and is redundant twice over: the entries are
    ``JsonValue`` that the projector already built in wire form, and the chunk pool is
    about to discover that all but the last of them are unchanged.

    Handing the live entries to the pool is safe because ``SessionProjector`` replaces
    entries instead of mutating them -- the same invariant its snapshot diffing relies on
    (see its class docstring). A changed entry is therefore a new object, which
    ``_plan_chunks`` sees as unequal, and an unchanged one compares equal by identity.
    """
    envelope_state = projection_state.model_copy(
        update={"snapshot": _projection_envelope(projection_state.snapshot)}
    )
    envelope = cast(
        dict[str, JsonValue], envelope_state.model_dump(mode="json", by_alias=True)
    )
    entries = projection_state.snapshot.history.entries
    if isinstance(entries, HistoryEntries):
        return envelope, entries
    return envelope, cast(list[JsonValue], list(entries))


def _attach_transcript(
    document: JsonValue, path: tuple[str, ...], items: list[JsonValue]
) -> None:
    node = document
    for key in path[:-1]:
        if not isinstance(node, dict):
            raise ValueError("chunked document is missing its transcript container")
        node = node.get(key)
    if not isinstance(node, dict) or node.get(path[-1]) != []:
        raise ValueError("chunked document envelope must hold an empty transcript")
    node[path[-1]] = items


def _plan_chunks(items: list[JsonValue], previous: _ChunkPlan | None) -> _ChunkPlan:
    """Reuse the previous publication's sealed chunks that still match ``items``.

    Reuse is verified rather than assumed: comparing the items costs a small
    fraction of re-encoding them, which is the whole point of the pool, and it
    keeps a rewritten history from silently publishing a stale chunk.
    """
    reused: list[_Chunk] = []
    start = 0
    if previous is not None:
        for chunk in previous.chunks:
            if not chunk.sealed:
                break
            contents = chunk.contents()
            end = start + len(contents)
            if end > len(items) or items[start:end] != contents:
                break
            reused.append(chunk)
            start = end
    return _ChunkPlan(chunks=tuple(reused) + tuple(_split_chunks(items[start:])))


def _without_bodies(plan: _ChunkPlan) -> _ChunkPlan:
    """The plan once published: the pool holds the bodies, and a chunk it lost is
    encoded again from its items.
    """
    return _ChunkPlan(
        chunks=tuple(
            chunk if chunk.body is None else _dataclass_replace(chunk, body=None)
            for chunk in plan.chunks
        )
    )


def _seals_at(size: int) -> bool:
    """Whether a chunk whose items' encodings plus one byte each total ``size`` is sealed."""
    return size >= _CHUNK_TARGET_BYTES


def _split_chunks(items: list[JsonValue]) -> Iterator[_Chunk]:
    pending: list[JsonValue] = []
    encoded: list[bytes] = []
    size = 0
    for item in items:
        body = canonical_json(item)
        pending.append(item)
        encoded.append(body)
        size += len(body) + 1
        if _seals_at(size):
            yield _seal_chunk(pending, encoded, sealed=True)
            pending, encoded, size = [], [], 0
    if pending:
        yield _seal_chunk(pending, encoded, sealed=False)


def _seal_chunk(
    items: list[JsonValue], encoded: list[bytes], *, sealed: bool
) -> _Chunk:
    body = _encode_chunk_body(encoded)
    return _Chunk(items=list(items), sha256=_sha256(body), sealed=sealed, body=body)


def _encode_chunk_body(encoded: list[bytes]) -> bytes:
    # Canonical JSON serializes an array positionally with no whitespace, so
    # joining canonically encoded elements is the canonical encoding of the array
    # and the elements never have to be re-encoded together.
    return b"[" + b",".join(encoded) + b"]"


def _write_chunks(chunk_root: Path, plan: _ChunkPlan | None) -> ChunkPublicationStats:
    """Publish the plan's chunks that the pool does not already hold."""
    if plan is None:
        return ChunkPublicationStats()
    stats = ChunkPublicationStats()
    for chunk in plan.chunks:
        path = chunk_root / f"{chunk.sha256}{_PLAIN_CHUNK_SUFFIX}"
        if path.exists():
            stats += ChunkPublicationStats(reused=1)
            continue
        if (chunk_root / f"{chunk.sha256}{_COMPRESSED_CHUNK_SUFFIX}").exists():
            stats += ChunkPublicationStats(reused=1, reused_compressed_only=1)
            continue
        body = chunk.body
        if body is None:
            # A reused chunk whose file a concurrent collection removed. Rebuild
            # it rather than publish a manifest naming a chunk that is not there.
            body = _encode_chunk_body([
                canonical_json(item) for item in chunk.contents()
            ])
            if _sha256(body) != chunk.sha256:
                raise ValueError("rebuilt chunk does not match its digest")
        _write_pooled_chunk(path, body)
        stats += ChunkPublicationStats(
            written=1, bytes_written=len(body), sealed=1 if chunk.sealed else 0
        )
    return stats


def _write_pooled_chunk(path: Path, body: bytes) -> None:
    # Content-addressed, so a concurrent publication writing the same name writes
    # the same bytes; replacing through a temporary keeps a reader from seeing a
    # partial one either way.
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        temporary.touch(mode=0o600, exist_ok=False)
        with temporary.open("wb") as file:
            file.write(body + b"\n")
            file.flush()
            os.fsync(file.fileno())
        _durable_replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _is_sealed_chunk_body(body: bytes) -> bool:
    """Whether a chunk with this encoding was sealed when it was published.

    Its encoding joins the items' encodings with commas inside brackets: one
    byte more than the size ``_split_chunks`` seals at.
    """
    return _seals_at(len(body) - 1)


def _write_chunk_skeleton(
    index_root: Path, digest: str, skeleton: tuple[EntrySkeleton, ...]
) -> None:
    path = index_root / f"{digest}.json"
    if path.exists():
        return
    _reject_symlink(index_root)
    index_root.mkdir(mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
    body = json.dumps(
        {
            "history_index_version": _HISTORY_INDEX_VERSION,
            "chunk": digest,
            "entries": [list(entry) for entry in skeleton],
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    _write_pooled_chunk(path, body)


def _file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _is_garbage(path: Path) -> bool:
    """Whether ``path`` holds bytes that are not JSON, as opposed to a document
    another build wrote (which stays for it).
    """
    try:
        json.loads(path.read_bytes())
    except ValueError:
        return True
    except OSError:
        return False
    return False


def _read_chunk_skeleton(
    index_root: Path, digest: str
) -> tuple[tuple[EntrySkeleton, ...], int] | None:
    """The saved skeleton of a history chunk and its size, or None when there is none to trust."""
    path = index_root / f"{digest}.json"
    try:
        _reject_symlink(path)
        body = path.read_bytes()
        document = json.loads(body)
    except (OSError, ValueError):
        return None
    if (
        not isinstance(document, dict)
        or document.get("history_index_version") != _HISTORY_INDEX_VERSION
        or document.get("chunk") != digest
        or not isinstance(rows := document.get("entries"), list)
    ):
        return None
    skeleton: list[EntrySkeleton] = []
    for row in rows:
        if (
            not isinstance(row, list)
            or len(row) != _SKELETON_FIELDS
            or not all(
                value is None or isinstance(value, str) for value in (*row[:4], row[6])
            )
            or not all(isinstance(value, int) for value in row[4:6])
        ):
            return None
        skeleton.append(cast(EntrySkeleton, tuple(row)))
    return tuple(skeleton), len(body)


def _validated_projection(
    value: JsonValue,
    stored_prefix: tuple[StoredHistoryChunk, ...],
    unreadable: set[str],
) -> ProjectionStateV1:
    """The projection document as read, its history behind ``stored_prefix``.

    Session API facts are read against the whole history; with a stored prefix
    the chunks' skeletons stand in for the entries they hold.
    """
    context = {_UNREADABLE_SPARSE_HISTORY_KEY: unreadable}
    if not stored_prefix:
        return ProjectionStateV1.model_validate(value, context=context)
    if not isinstance(value, dict):
        raise ValueError("projection state must be an object")
    document = dict(value)
    saved_facts = document.pop("session_api", None)
    projection = ProjectionStateV1.model_validate(document, context=context)
    snapshot = projection.snapshot
    history = HistoryEntries(stored_prefix, snapshot.history.entries)
    snapshot = snapshot.model_copy(
        update={"history": snapshot.history.model_copy(update={"entries": history})}
    )
    facts = (
        None
        if saved_facts is None
        else SessionApiFactsV1.model_validate(
            _loaded_session_api(saved_facts, snapshot, unreadable)
        )
    )
    return projection.model_copy(update={"snapshot": snapshot, "session_api": facts})


def _read_pooled_chunk(chunk_root: Path, digest: str) -> bytes:
    compressed = chunk_root / f"{digest}{_COMPRESSED_CHUNK_SUFFIX}"
    _reject_symlink(compressed)
    try:
        data = compressed.read_bytes()
    except FileNotFoundError:
        return _read_document_body(chunk_root / f"{digest}{_PLAIN_CHUNK_SUFFIX}")
    inflater = zlib.decompressobj(wbits=_GZIP_WBITS)
    try:
        body = inflater.decompress(data, _MAX_INFLATED_CHUNK_BYTES + 1)
    except zlib.error as exc:
        raise ValueError(f"stored chunk is not valid gzip: {digest}") from exc
    if inflater.unconsumed_tail:
        raise ValueError(f"stored chunk inflates past its size limit: {digest}")
    if not inflater.eof or inflater.unused_data:
        raise ValueError(f"stored chunk is not valid gzip: {digest}")
    return _strip_document_newline(body, compressed.name)


_SHARED_STRING_MIN_LENGTH = 64


def _share_strings(value: JsonValue, strings: dict[str, str]) -> None:
    """Point equal decoded strings of ``value`` at one object.

    A tool entry stored before ``outputText`` was derived keeps its output both
    as content text and as ``outputText``, and long prompts repeat across
    entries: one decode makes a separate copy of each.
    """
    stack: list[JsonValue] = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, item in node.items():
                if type(item) is str:
                    if len(item) >= _SHARED_STRING_MIN_LENGTH:
                        node[key] = strings.setdefault(item, item)
                elif isinstance(item, dict | list):
                    stack.append(item)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                if type(item) is str:
                    if len(item) >= _SHARED_STRING_MIN_LENGTH:
                        node[index] = strings.setdefault(item, item)
                elif isinstance(item, dict | list):
                    stack.append(item)


def _read_chunked_transcript(
    chunk_root: Path,
    digests: tuple[str, ...],
    cache: _ChunkCache,
    on_chunk: Callable[[str, bytes, list[JsonValue]], None] | None = None,
) -> tuple[list[JsonValue], int]:
    items: list[JsonValue] = []
    size = 0
    strings: dict[str, str] = {}
    for digest in digests:
        body = cache.read(chunk_root, digest, keep=False)
        size += len(body)
        # Parsed per read rather than cached: the items land in a document the
        # caller owns, and sharing them would let one load mutate another's.
        chunk = json.loads(body)
        if not isinstance(chunk, list):
            raise ValueError(f"stored chunk is not a transcript run: {digest}")
        _share_strings(chunk, strings)
        if on_chunk is not None:
            on_chunk(digest, body, chunk)
        items.extend(cast(list[JsonValue], chunk))
    return items, size


def _read_trailing_chunks(
    chunk_root: Path, digests: tuple[str, ...], entries: int, cache: _ChunkCache
) -> tuple[list[JsonValue], int, int]:
    """The newest chunks holding ``entries`` entries, the bytes read, and how
    many chunks were read.
    """
    runs: list[list[JsonValue]] = []
    held = 0
    size = 0
    strings: dict[str, str] = {}
    for digest in reversed(digests):
        if held >= entries:
            break
        body = cache.read(chunk_root, digest, keep=False)
        size += len(body)
        chunk = json.loads(body)
        if not isinstance(chunk, list):
            raise ValueError(f"stored chunk is not a transcript run: {digest}")
        _share_strings(chunk, strings)
        runs.append(cast(list[JsonValue], chunk))
        held += len(chunk)
    return [item for run in reversed(runs) for item in run], size, len(runs)


def _names_an_id_held_twice(
    delta: ProjectionDelta,
    entries: Sequence[JsonObject],
    unread_names_any: Callable[[set[str]], bool] | None,
) -> bool:
    """Whether an op replaces or removes an id that two entries of the history
    share, where a whole history picks the first of them, which this page may not
    have: a second one of the page, or one in the chunks left on disk.
    """
    ids = {op.id for op in delta if isinstance(op, ReplaceEntryOp | RemoveEntryOp)}
    if not ids:
        return False
    seen: set[JsonValue] = set()
    for entry_id in projection_entry_ids(entries):
        if entry_id in ids and entry_id in seen:
            return True
        seen.add(entry_id)
    held = ids & seen
    return bool(held) and unread_names_any is not None and unread_names_any(held)


def _advance_tail(
    projection: ProjectionStateV1,
    session_metadata: SessionMetadataV1,
    journal: tuple[ProjectionDeltaRecordV1 | SessionRelocatedRecordV1, ...],
    entries: int,
    unread_names_any: Callable[[set[str]], bool] | None,
) -> tuple[ProjectionStateV1, SessionMetadataV1] | None:
    """The projection of a history's newest entries, and the session metadata,
    once the journal's records are applied.

    None when a record needs older entries than were read: it sets the whole
    history, names an entry not among them, or leaves fewer than a page and the
    cursor before it of a history only partly read.
    """
    for record in journal:
        if any(isinstance(op, SetHistoryEntriesOp) for op in record.payload.delta):
            return None
        if _names_an_id_held_twice(
            record.payload.delta, projection.snapshot.history.entries, unread_names_any
        ):
            return None
        try:
            projection = _projection_after(projection, record)
        except ValueError:
            return None
        if isinstance(record, SessionRelocatedRecordV1):
            session_metadata = record.payload.metadata
    if (
        journal
        and unread_names_any is not None
        and len(projection.snapshot.history.entries) <= entries
    ):
        return None
    return projection, session_metadata


def _tail_subagents(value: object) -> SubagentRuntimeState | None:
    """The subagent records of a tail read, or None when they are absent or this
    build cannot read them: a closed root then lists none, and the read stays
    the cheap tail one instead of falling back to a full load on every read.
    """
    if value is None:
        return None
    try:
        return SubagentRuntimeState.model_validate(value)
    except ValueError:
        logger.warning("Subagent records left out of a stored read", exc_info=True)
        return None


def _projection_tail(
    projection: ProjectionStateV1,
    history: list[JsonObject] | list[JsonValue],
    entries: int,
    session_metadata: SessionMetadataV1,
    *,
    is_log: bool = False,
    subagents: SubagentRuntimeState | None = None,
) -> ProjectionTail:
    kept = history_window(cast(list[JsonObject], history), entries)
    older = len(history) - len(kept)
    before = (
        history_entry_id(cast(list[JsonObject], history), older - 1) if older else None
    )
    snapshot = projection.snapshot
    return ProjectionTail(
        projection_state=projection.model_copy(
            update={
                "snapshot": snapshot.model_copy(
                    update={
                        "history": snapshot.history.model_copy(
                            update={"entries": list(kept)}
                        )
                    }
                ),
                "session_api": None,
            }
        ),
        session_metadata=session_metadata,
        before=before,
        is_log=is_log,
        subagents=subagents,
    )


def _narrowed_tail(tail: ProjectionTail, entries: int) -> ProjectionTail:
    history = tail.projection_state.snapshot.history.entries
    if len(history) <= entries:
        return tail
    return _projection_tail(
        tail.projection_state,
        history,
        entries,
        tail.session_metadata,
        is_log=tail.is_log,
        subagents=tail.subagents,
    )


def _collect_chunks(
    session_root: Path, generation_root: Path, *, skeletons: bool = True
) -> None:
    """Remove pooled chunks no retained manifest names.

    Chunks outlive the generation that introduced them, so discarding a
    generation directory does not collect them.
    """
    chunk_root = session_root / _CHUNKS_DIRNAME
    try:
        pooled = [
            (path, match.group(1))
            for path in chunk_root.iterdir()
            if (match := _CHUNK_FILE_PATTERN.fullmatch(path.name)) is not None
        ]
        generations = [
            path
            for path in generation_root.iterdir()
            if _GENERATION_PATTERN.fullmatch(path.name) is not None
        ]
    except OSError:
        return
    referenced: set[str] = set()
    for generation in generations:
        try:
            manifest = GenerationManifestV1.model_validate(
                json.loads(_read_document_body(generation / "manifest.json"))
            )
        except (OSError, ValueError):
            # A manifest that cannot be read cannot license collecting anything:
            # its chunks are unknown, so every one of them has to be kept.
            return
        referenced.update(manifest.checkpoint.chunks or ())
        referenced.update(manifest.projection_state.chunks or ())
        referenced.update(manifest.runtime_state.chunks or ())
    for path, digest in pooled:
        # The generation is already published, so nothing here may fail the
        # commit. What survives stays unreachable and the next sweep collects it.
        if digest in referenced or path.is_symlink():
            continue
        try:
            path.unlink()
        except OSError:
            continue
    if skeletons:
        _collect_chunk_skeletons(session_root / _HISTORY_INDEX_DIRNAME, referenced)


def _collect_chunk_skeletons(index_root: Path, referenced: set[str]) -> None:
    try:
        skeletons = [
            path
            for path in index_root.iterdir()
            if (match := _SKELETON_FILE_PATTERN.fullmatch(path.name)) is not None
            and match.group(1) not in referenced
        ]
    except OSError:
        return
    for path in skeletons:
        with suppress(OSError):
            if not path.is_symlink():
                path.unlink()


def _write_document(path: Path, value: JsonValue) -> bytes:
    """Emit one canonical document, refusing any that would outgrow the cap.

    A Session that reaches this is in trouble either way: the refusal is not one
    operation but every publication from here on, and nothing in the Session can
    shrink the document, because the prune has already run by the time the size
    is known. What it keeps is the last generation, so the Session still reads,
    exports and deletes -- permanently read-only rather than permanently lost,
    which is what refusing the same bytes on the way back in would make it.
    """
    canonical = canonical_json(value)
    if len(canonical) + 1 > _MAX_DOCUMENT_BYTES:
        raise HarnessStoreCapacityError(
            f"stored JSON document is at capacity: {path.name}"
        )
    path.touch(mode=0o600, exist_ok=False)
    with path.open("wb") as file:
        file.write(canonical + b"\n")
        file.flush()
        os.fsync(file.fileno())
    return canonical


def _replace_document(path: Path, value: JsonValue) -> bytes:
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        body = _write_document(temporary, value) + b"\n"
        _durable_replace(temporary, path)
        _fsync_directory(path.parent)
        return body
    finally:
        if temporary.exists():
            temporary.unlink()


def _verify_published_documents(
    generation_dir: Path, manifest: GenerationManifestV1, manifest_sha256: str
) -> None:
    descriptors: list[StoredFileV1] = [
        StoredFileV1(path="manifest.json", sha256=manifest_sha256),
        manifest.checkpoint,
        manifest.runtime_state,
        manifest.projection_state,
    ]
    for descriptor in descriptors:
        body = _read_document_body(generation_dir / descriptor.path)
        if _sha256(body) != descriptor.sha256:
            raise ValueError(
                f"published document does not match its digest: {descriptor.path}"
            )


def _read_referenced_document(
    generation_dir: Path, descriptor: StoredFileV1
) -> tuple[JsonValue, int]:
    path = generation_dir / descriptor.path
    body = _read_document_body(path)
    # Digesting the bytes as they sit on disk pins them to exactly what
    # `_write_document` emitted, and what it emitted was canonical. Parsing the
    # document and re-deriving its canonical form to digest that instead only
    # re-proves the same thing, and these are the documents that carry the whole
    # conversation, so re-deriving them dominates the cost of a load.
    if _sha256(body) != descriptor.sha256:
        raise ValueError(f"stored record digest mismatch: {descriptor.path}")
    return cast(JsonValue, json.loads(body)), len(body)


def _read_document_bytes(path: Path) -> tuple[JsonValue, bytes]:
    body = _read_document_body(path)
    value = cast(JsonValue, json.loads(body))
    canonical = canonical_json(value)
    if body != canonical:
        raise ValueError(f"stored JSON document is not canonical: {path.name}")
    return value, canonical


def _read_document_body(path: Path) -> bytes:
    # No size limit: publication enforces the cap, and a generation an earlier
    # build grew past it is recovered or deleted only by reading it.
    _reject_symlink(path)
    return _strip_document_newline(path.read_bytes(), path.name)


def _strip_document_newline(data: bytes, name: str) -> bytes:
    if not data.endswith(b"\n"):
        raise ValueError(f"stored JSON document is not newline terminated: {name}")
    return data[:-1]


def _create_empty_file(path: Path) -> None:
    _reject_symlink(path)
    if path.exists():
        return
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        temporary.touch(mode=0o600, exist_ok=False)
        with temporary.open("r+b") as file:
            os.fsync(file.fileno())
        _durable_replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        if temporary.exists():
            temporary.unlink()


def _record_recovery_in_history(
    projection: ProjectionStateV1, *, discarded: int
) -> ProjectionStateV1:
    """Leave a mark in the conversation where a repair cut it short.

    A journal can hold many turns, and a repair drops every entry after the
    record that no longer replays. Without an entry saying so, the only account
    of the missing work is a log line the person reading the conversation will
    never see.
    """
    if discarded <= 0:
        return projection
    snapshot = projection.snapshot
    now = int(datetime.now(UTC).timestamp() * 1000)
    entry: JsonObject = {
        "type": "checkpoint",
        "id": f"checkpoint-recovered-{projection.snapshot_sequence}",
        "sessionId": projection.session_id,
        "turnId": None,
        "createdAt": now,
        "updatedAt": now,
        "generationStatus": "completed",
        "relatedEntryId": None,
        "inputEntryId": None,
        "kind": "recovered",
        "message": "Recovered after an interrupted session",
        "details": {"discardedEntries": discarded},
    }
    history = snapshot.history.model_copy(
        update={"entries": [*snapshot.history.entries, entry]}
    )
    return projection.model_copy(
        update={"snapshot": snapshot.model_copy(update={"history": history})}
    )


def _empty_journal_segment(path: Path) -> None:
    """Replace a segment with an empty one, atomically.

    A truncation in place would be visible half-done to a reader that opened the
    file first; the replacement is never observed as anything but the old
    contents or none.
    """
    _reject_symlink(path)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        temporary.touch(mode=0o600, exist_ok=False)
        with temporary.open("r+b") as file:
            os.fsync(file.fileno())
        _durable_replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        if temporary.exists():
            temporary.unlink()


def _fsync_directory(path: Path) -> None:
    if _is_windows():
        # Windows directory handles do not support the POSIX fsync protocol.
        # Every metadata publication in this store uses MoveFileExW with
        # MOVEFILE_WRITE_THROUGH instead.
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"stored path cannot be a symbolic link: {path}")


def _reject_symlink_components(root: Path, path: Path) -> None:
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"stored path escapes its configured root: {path}") from exc
    current = root
    _reject_symlink(current)
    for part in relative.parts:
        current /= part
        _reject_symlink(current)


def _discard_superseded(generation_root: Path, journal_root: Path) -> None:
    _discard_all_but_newest(generation_root, _GENERATION_PATTERN, shutil.rmtree)
    _discard_all_but_newest(journal_root, _JOURNAL_SEGMENT_PATTERN, Path.unlink)


def _discard_all_but_newest(
    directory: Path, pattern: re.Pattern[str], discard: Callable[[Path], object]
) -> None:
    # The generation is already published, so nothing here may fail the commit.
    # What survives an error stays unreachable and the next publication collects it.
    try:
        entries = sorted(
            (
                path
                for path in directory.iterdir()
                if pattern.fullmatch(path.name) is not None
            ),
            key=lambda path: path.name,
        )
    except OSError:
        return
    for path in entries[:-_RETAINED_GENERATIONS]:
        # Never collect through a link out of the store; `load` rejects one anyway.
        if path.is_symlink():
            continue
        try:
            discard(path)
        except OSError:
            continue


def _next_generation(generation_root: Path, snapshot_sequence: int) -> str:
    existing = (
        [
            int(path.name)
            for path in generation_root.iterdir()
            if _GENERATION_PATTERN.fullmatch(path.name) is not None
        ]
        if generation_root.exists()
        else []
    )
    generation = max(snapshot_sequence, max(existing, default=-1) + 1)
    if generation > _MAX_GENERATION:
        raise ValueError("Unified session generation is exhausted")
    return f"{generation:016d}"


@contextmanager
def _lease_directory_lock(directory: Path) -> Iterator[None]:
    # Unlike touch, this keeps the registry mtime unchanged for polling readers.
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    file = os.fdopen(os.open(directory / ".registry", flags, 0o600), "r+b")
    try:
        _acquire_file_lock(file, blocking=True)
    except BaseException:
        file.close()
        raise
    try:
        yield
    finally:
        try:
            _release_file_lock(file)
        finally:
            file.close()


def _acquire_file_lock(file: Any, *, blocking: bool = False) -> None:
    if _is_windows():
        msvcrt = cast(Any, __import__("msvcrt"))
        if blocking:
            _acquire_windows_lock_blocking(file, msvcrt)
            return

        # Byte 0, past the end of an empty file: Windows locks it all the
        # same, so the file is never written. Raw lseek: the lock starts at
        # the descriptor's position.
        os.lseek(file.fileno(), 0, os.SEEK_SET)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError from exc
        return
    import fcntl

    try:
        operation = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(file.fileno(), operation)
    except OSError as exc:
        raise BlockingIOError from exc


def _acquire_windows_lock_blocking(file: Any, msvcrt: Any) -> None:
    """Take the Windows byte-range lock, retrying brief contention.

    Raises BlockingIOError, chained from the CRT error, when the lock stays
    held past the retry budget or when the failure is not contention.
    """
    deadline = time.monotonic() + _WINDOWS_LOCK_TIMEOUT_SECONDS
    while True:
        # Raw lseek: the lock starts at the descriptor's position.
        os.lseek(file.fileno(), 0, os.SEEK_SET)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            now = time.monotonic()
            if exc.errno not in _WINDOWS_LOCK_CONTENTION_ERRNOS or now >= deadline:
                raise BlockingIOError from exc
            time.sleep(
                min(
                    _WINDOWS_LOCK_RETRY_INTERVAL_SECONDS
                    + random.uniform(0.0, _WINDOWS_LOCK_RETRY_JITTER_SECONDS),
                    deadline - now,
                )
            )


def _release_file_lock(file: Any) -> None:
    if _is_windows():
        msvcrt = cast(Any, __import__("msvcrt"))

        # Raw lseek, matching _acquire_file_lock.
        os.lseek(file.fileno(), 0, os.SEEK_SET)
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(file.fileno(), fcntl.LOCK_UN)


def durable_replace(source: Path, target: Path) -> None:
    """Move ``source`` over ``target``, retrying Windows sharing violations."""
    _durable_replace(source, target)


def _durable_replace(source: Path, target: Path) -> None:
    if not _is_windows():
        os.replace(source, target)
        return
    _windows_replace(source, target)


def _retry_windows_transient(operation: Callable[[], None]) -> None:
    # Antivirus scanners, indexers, and concurrent readers briefly hold files open.
    for attempt in range(_WINDOWS_REPLACE_ATTEMPTS):
        try:
            operation()
            return
        except OSError as exc:
            if (
                getattr(exc, "winerror", None) not in _WINDOWS_TRANSIENT_ERRORS
                or attempt == _WINDOWS_REPLACE_ATTEMPTS - 1
            ):
                raise
            time.sleep(_WINDOWS_REPLACE_BASE_DELAY_SECONDS * 2**attempt)


def _windows_replace(source: Path, target: Path) -> None:
    _retry_windows_transient(lambda: _move_file_ex(source, target))


def _move_file_ex(source: Path, target: Path) -> None:
    import ctypes
    from ctypes import wintypes

    windows_ctypes = cast(Any, ctypes)
    move_file_ex = windows_ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    move_file_ex.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    move_file_ex.restype = wintypes.BOOL
    movefile_replace_existing = 0x1
    movefile_write_through = 0x8
    if not move_file_ex(
        str(source), str(target), movefile_replace_existing | movefile_write_through
    ):
        raise windows_ctypes.WinError(windows_ctypes.get_last_error())


def _is_windows() -> bool:
    return os.name == "nt"


def _validate_session_id(session_id: str) -> None:
    if _SESSION_ID_PATTERN.fullmatch(session_id) is None:
        raise ValueError(f"invalid session ID: {session_id!r}")


def _require_sorted_unique[ItemT](
    items: Iterable[ItemT], key: Any, description: str
) -> None:
    values = [key(item) for item in items]
    if values != sorted(values) or len(values) != len(set(values)):
        raise ValueError(f"{description} values must be sorted and unique")


def _require_unique[ItemT](items: Iterable[ItemT], key: Any, description: str) -> None:
    values = [key(item) for item in items]
    if len(values) != len(set(values)):
        raise ValueError(f"{description} values must be unique")


def _timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


__all__ = [
    "ActionIntentPayloadV1",
    "ActionResultPayloadV1",
    "AppendEntryOp",
    "ApprovalDecisionV1",
    "ApprovalRecordV1",
    "CallbackRegisteredPayloadV1",
    "CallbackResolvedPayloadV1",
    "ChildStopV1",
    "CommandReservation",
    "CommittedHistoryV1",
    "ExternalImportMetadataV1",
    "GenerationManifestV1",
    "HarnessStoreCapacityError",
    "HeldGeneration",
    "HistoryLoadPolicy",
    "IdleStartsV1",
    "ImportProvenanceV1",
    "InteropAssistantContentPartV1",
    "InteropAssistantMessageV1",
    "InteropContentBlockV1",
    "InteropFileImageFallbackV1",
    "InteropHistoryMessageV1",
    "InteropImageContentBlockV1",
    "InteropSystemMessageV1",
    "InteropToolMessageV1",
    "InteropUserMessageV1",
    "JournalRecordExceedsPageError",
    "LegacyInteropSourceV1",
    "ManagedProcessV1",
    "PendingInternalCommand",
    "PluginLockEntryV1",
    "PluginLockV1",
    "PreparedProcessStartV1",
    "ProcessNotificationSubmittedPayloadV1",
    "ProcessOperationDispatchedPayloadV1",
    "ProcessStateChangedPayloadV1",
    "ProjectionAdvancedPayloadV1",
    "ProjectionDelta",
    "ProjectionDeltaPayloadV1",
    "ProjectionOp",
    "ProjectionStateV1",
    "ProjectionTail",
    "RemoveEntryOp",
    "ReplaceEntryOp",
    "RuntimeActionV1",
    "RuntimeStateV3",
    "SessionApiFactsV1",
    "SessionLease",
    "SessionMetadataV1",
    "SessionPin",
    "SetEnvelopeOp",
    "SetHistoryEntriesOp",
    "SparseHistoryPositionsV1",
    "StoredSession",
    "SubmittedProcessNotificationV1",
    "UnifiedInteropSourceV1",
    "UnifiedSessionStore",
    "apply_projection_delta",
    "canonical_json",
    "committed_history",
    "compute_projection_delta",
    "durable_replace",
    "empty_runtime_state",
    "parse_stored_settings",
    "sha256_json",
    "stored_reply",
    "transition_sha256",
]
