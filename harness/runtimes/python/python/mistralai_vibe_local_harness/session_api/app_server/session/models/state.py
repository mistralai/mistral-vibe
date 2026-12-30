"""Public Session catalog and retained state views."""

from typing import Annotated, Literal, Self

from pydantic import ConfigDict, Field, model_validator

from ....session_values import EXPERIMENTAL
from ....session_values import (
    CancelledCause as CancelledCause,
)
from ....session_values import (
    CancelledTermination as CancelledTermination,
)
from ....session_values import (
    CompletedStopReason as CompletedStopReason,
)
from ....session_values import (
    CompletedTermination as CompletedTermination,
)
from ....session_values import (
    FailedTermination as FailedTermination,
)
from ....session_values import (
    RetryCategory as RetryCategory,
)
from ....session_values import (
    Termination as Termination,
)
from ....session_values import (
    UnknownTermination as UnknownTermination,
)
from .base import SessionModel
from .callbacks import SessionCallback
from .common import (
    EventId,
    HistoryEntryId,
    SessionId,
    SessionStatus,
    TurnId,
    TurnStatus,
    UnixMs,
    UnknownValue,
)
from .history import HistoryEntry

type SortDirection = Literal["forward", "backward"]
type BackgroundProcessStatus = Literal["running", "completed", "failed", "stopped", "orphaned"]


class ListPageRequest(SessionModel):
    """Continue a fixed-order catalog or graph listing with its opaque cursor."""

    cursor: str | None = None
    limit: Annotated[int, Field(ge=1)] = 50


class PageRequest(SessionModel):
    cursor: str | None = None
    limit: Annotated[int, Field(ge=1)] = 50
    direction: SortDirection = "backward"


class Page[ItemT](SessionModel):
    items: list[ItemT] = Field(default_factory=list)
    next_cursor: str | None = None
    previous_cursor: str | None = None


class SessionTokenUsage(SessionModel):
    """Token counts the provider reported, summed over the model calls the field holding it counts.

    It keeps only input, output and cached input tokens: the tokens the provider wrote to its
    cache are counted in ``inputTokens``, and the tokens the model spent reasoning in
    ``outputTokens``.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    input_tokens: int = Field(ge=0, description="The tokens the model read, cached ones included.")
    output_tokens: int = Field(ge=0, description="The tokens the model wrote.")
    cached_input_tokens: int = Field(
        ge=0,
        description=(
            "The input tokens read from the provider's cache. They are part of `inputTokens`: "
            "do not add them to it."
        ),
    )


class TurnState(SessionModel):
    id: TurnId
    status: TurnStatus | UnknownValue
    started_at: UnixMs | None = None
    completed_at: UnixMs | None = None
    history_entry_ids: list[HistoryEntryId] = Field(default_factory=list)
    termination: Termination | None = None
    started_after_event_id: EventId | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The id of the Session event just before this Turn's turn_started event. Reading "
            "the Session's events after it gives the Turn's events from its start. Absent when "
            "the host does not record it."
        ),
    )
    terminated_event_id: EventId | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The id of the Session event that ended this Turn: its turn_terminated event. Reading "
            "the Session's events after it gives the events after the Turn's end. Absent while "
            "the Turn runs, and when the host does not record it."
        ),
    )
    usage: SessionTokenUsage | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Tokens of the replies this Turn added to the model context and of the automatic "
            "compactions inside it, counted like `SessionState.usage`. Final once the Turn ends. "
            "A compaction between Turns counts only in `SessionState.usage`. `turn_updated` and "
            "`turn_terminated` carry the Turn's current usage; a client replaces this usage "
            "with the event's, and an event without usage clears it. Absent until the runtime "
            "reports usage for this Turn, or when the runtime does not count usage per Turn."
        ),
    )

    @model_validator(mode="after")
    def validate_termination(self) -> Self:
        # A status from a newer Runtime says nothing this reader can check.
        if isinstance(self.status, UnknownValue):
            return self
        if self.status == "terminated" and self.termination is None:
            raise ValueError("A terminated turn requires termination details")
        if self.status != "terminated" and self.termination is not None:
            raise ValueError("A non-terminal turn cannot have termination details")
        if self.status != "terminated" and self.terminated_event_id is not None:
            raise ValueError("A non-terminal turn cannot have an end event id")
        return self


class Session(SessionModel):
    """Catalog view for one stored Session."""

    id: SessionId
    root_session_id: SessionId
    parent_session_id: SessionId | None = None
    title: str | None = None
    preview: str = Field(
        default="",
        description=(
            "The text of the first user prompt that holds text, on one line and cut to"
            " 200 characters; empty until there is one."
        ),
    )
    status: SessionStatus | UnknownValue
    termination: Termination | None = None
    created_at: UnixMs
    updated_at: UnixMs
    archived_at: UnixMs | None = None
    content_encrypted: bool = Field(
        default=False, exclude_if=lambda value: not value, json_schema_extra=EXPERIMENTAL
    )
    """Whether the Session's content is encrypted with a key that the control plane does not hold.

    The client that creates the Session sets it, and it never changes. In such a Session, history
    entries, callbacks, callback answers and the content blocks a client sends use their encrypted
    models, such as ``EncryptedHistoryEntry``. This field is experimental: a minor release can
    change it without a compatibility path."""

    @model_validator(mode="after")
    def validate_termination(self) -> Self:
        # A status from a newer Runtime says nothing this reader can check.
        if isinstance(self.status, UnknownValue):
            return self
        if self.status == "terminated" and self.termination is None:
            raise ValueError("A terminated Session requires termination details")
        if self.status != "terminated" and self.termination is not None:
            raise ValueError("A non-terminal Session cannot have termination details")
        return self


class BackgroundProcess(SessionModel):
    """One background process of a Session, as the model started it.

    `orphaned` means the Runtime lost track of the process, for example after a restart, and
    cannot say how it ended. `exitCode` is set only for `completed` and `failed`.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    process_id: str
    command: str
    description: str | None = Field(default=None, exclude_if=lambda value: value is None)
    status: BackgroundProcessStatus | UnknownValue
    exit_code: int | None = Field(default=None, exclude_if=lambda value: value is None)
    started_at: UnixMs


class RetryState(SessionModel):
    """A model call of the active Turn failed and the runtime will try it again.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    turn_id: TurnId = Field(description="The Turn whose model call is waiting to be retried.")
    call_id: str = Field(
        description=(
            "The model call waiting to be retried, unique within the Session. A clearing "
            "`session_retry_updated` names it, so a reader can tell whose retry ended."
        ),
    )
    category: RetryCategory | UnknownValue = Field(
        description=(
            "Why the call failed: the provider limited the rate, failed, timed out, could not be "
            "reached (`connection`), or `unknown`. A category added later is kept as an unknown "
            "value; treat it like `unknown`."
        ),
    )
    detail: str = Field(
        description=(
            "The failure in fixed wording, for display: an HTTP status such as `HTTP 429 Too "
            "Many Requests`, an error type such as `ReadError`, or a fixed phrase. Never the "
            "provider's error text."
        ),
    )
    retry_at: UnixMs = Field(
        description=(
            "When the runtime tries again. A time in the past means the retry is running. A "
            "Host that sends this notice slowly can start the retry after `retryAt`."
        )
    )
    retry_attempt: Annotated[int, Field(ge=1)] = Field(
        description=(
            "The number of the coming retry, 1 for the first. A restart of a broken stream "
            "keeps counting; a call the runtime runs again from scratch, as after a stall, "
            "counts from 1 again with the same `callId`."
        ),
    )


class SessionState(SessionModel):
    """Public projection returned by stateless Session reads."""

    session: Session
    active_turn_id: TurnId | None = None
    history: Page[HistoryEntry] | None = None
    turns: Page[TurnState] | None = None
    active_callbacks: list[SessionCallback] = Field(default_factory=list)
    usage: SessionTokenUsage | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "The Session's token usage: tokens of the replies the runtime added to the model "
            "context and of its successful compactions, including compactions between Turns. "
            "Discarded replies, subagents and calls made outside the runtime are not counted, so "
            "it can be lower than the usage the provider reports. Absent until the runtime "
            "reports any usage, and in a deployed agent's Session whose Agents API does not "
            "ask for it."
        ),
    )
    context_tokens: Annotated[int, Field(ge=0)] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "The Session's context size: input plus output tokens of the latest reply added to "
            "the model context, the size the runtime compares with its compaction threshold. "
            "Absent when the runtime has no measurement, for example before the first reply, in "
            "a new or forked Session, after a compaction, or after a change of the model or its "
            "settings, and in a deployed agent's Session whose Agents API does not ask for "
            "it."
        ),
    )
    background_processes: list[BackgroundProcess] = Field(
        default_factory=list,
        exclude_if=lambda processes: not processes,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "The Session's background processes, ordered by `startedAt` then `processId`: the "
            "running ones and the most recently finished ones. Absent means the same as empty. "
            "`background_processes_updated` replaces the list on each change. Only a Host that "
            "reports background processes to clients fills it; on any other, it stays empty "
            "even while processes run."
        ),
    )
    retrying: RetryState | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "The model call the runtime will try again, and when. Absent while no retry is "
            "pending. Only a Host that reports retries fills it, so absence does not mean no "
            "retry is pending."
        ),
    )
