"""Transport contract for the stateless Session Protocol."""

from collections.abc import AsyncIterator
from typing import Annotated, Final, Literal, Protocol, Self, runtime_checkable
from uuid import UUID

from pydantic import Field

from ...session_values import EXPERIMENTAL
from .models.base import SessionModel
from .models.common import ProtocolError
from .models.events import ClientTransportStreamItem
from .procedures.session import (
    BackgroundProcessOutputChunk,
    BackgroundProcessOutputParams,
    CallbacksTreeParams,
    CallbacksTreeResponse,
    EventsReadParams,
)


class UnsupportedSessionProcedureError(RuntimeError):
    """A Session transport cannot implement one procedure without changing its contract."""

    def __init__(
        self,
        *,
        method: str,
        backend: str,
        reason: str,
    ) -> None:
        self.method = method
        self.backend = backend
        self.reason = reason
        super().__init__(
            f"Session procedure {method!r} is unsupported by backend {backend!r}: {reason}"
        )


CHILD_SESSION_PUBLIC_ACCESS = (
    "a client may read a subagent's session, answer its callbacks, rename or archive it, "
    "and interrupt one exact running turn; to redirect a subagent, message or steer its parent"
)

CHILD_SESSION_OWN_PROCEDURES: Final = frozenset(
    {"app_server/session/instructions/upsert", "app_server/session/instructions/delete"}
)
"""What a subagent's own hooks may call on its session, which a client may not."""

CHILD_SESSION_COMMAND_REFUSED = "child_session_command_refused"
"""The wire code of a served refusal of a client command on a subagent's session.

The Vibe Agents API sends it as the `detail.code` of a 403, and the SDK transport turns it into
`ChildSessionProcedureRefusedError`.
"""

SESSION_FORK_REFUSED = "session_fork_refused"
"""The wire code of the Agents API's refusal to fork a session.

The Vibe Agents API sends it as the `detail.code` of a 422 whose `refusal` is a
`SessionForkRejectedCode`. Not exported from the package, unlike
`CHILD_SESSION_COMMAND_REFUSED`: only an experimental route sends it.
"""

SESSION_CONFIG_REJECTED = "session_config_rejected"
"""The wire code of the Agents API's refusal of a fork's `agent_config`.

The Vibe Agents API sends it as the `detail.code` of a 422 whose `refusal` is a
`SessionConfigRejectedCode` and whose `fields` names the refused fields. Not exported from the
package: only an experimental route sends it.
"""

FORK_NOT_STARTED = "fork_not_started"
"""The wire code of a fork the Agents API created and then deleted, as its run could not read the
source's history.

The Vibe Agents API sends it as the `detail.code` of a 503. Nothing of the fork is left, and a
repeat with the same idempotency key creates it again. Not exported from the package: only an
experimental route sends it.
"""

SESSION_START_NOT_ACCEPTED = "session_start_not_accepted"
"""The wire code of the Agents API's refusal to start a Session of an agent that takes no Session
start.

The Vibe Agents API sends it as the `detail.code` of a 409, before the start claims anything. Not
exported from the package: only an experimental feature sends it.
"""


class ChildSessionProcedureRefusedError(UnsupportedSessionProcedureError):
    """A client asked a subagent's session for something only its parent agent may do.

    Starting, steering, or messaging a subagent belongs to its parent agent. Every host
    refuses these procedures with this error before it applies anything.
    """

    def __init__(
        self,
        *,
        method: str,
        backend: str,
        reason: str = CHILD_SESSION_PUBLIC_ACCESS,
    ) -> None:
        super().__init__(method=method, backend=backend, reason=reason)
        self.args = (f"Session procedure {method!r} is refused on a subagent's session: {reason}",)


class SessionTurnConflictError(RuntimeError):
    """A Turn command named a Turn that is not the Session's active Turn.

    The Turn already ended, or another Turn is running. Nothing was applied.
    Read the Session to find its active Turn.
    """


class SessionTerminatedError(RuntimeError):
    """The Session is closed or terminal and accepts no further procedures."""


class SessionIdempotencyConflictError(RuntimeError):
    """An idempotency key was reused with different input.

    A repeated key returns its first request's result, so the hosts in this
    package do not raise it. A key reused with a different request gets an
    unspecified result.
    """

    def __init__(self, *, idempotency_key: str) -> None:
        self.idempotency_key = idempotency_key
        super().__init__(f"Idempotency key {idempotency_key!r} was reused with different input")


class SessionBusyError(RuntimeError):
    """The Session cannot accept the message yet and committed nothing.

    It also covers a temporary server-side outage where nothing was applied, for example
    the upload storage at message admission. A transport that retries a busy answer does so
    for a bounded time first. Retry the same request later.
    """


class SessionTurnActiveError(SessionBusyError):
    """A Turn start, a move or a fork was refused because a Turn of the Session is running.

    Nothing was applied. ``active_turn_id`` is the running Turn. Once that Turn ends, the same
    idempotency key starts a Turn, and a move or a fork can be retried. A fork without
    ``after_turn_id`` gets this error while a compaction during the running Turn has merged the
    ended Turns with it, or while the Session's conversation was saved before Turns were
    labelled.
    """

    def __init__(self, message: str, *, active_turn_id: str) -> None:
        super().__init__(message)
        self.active_turn_id = active_turn_id


class SessionInstructionsRejectedError(RuntimeError):
    """The Session refused these instructions and applied nothing.

    It refuses instructions that would not fit the room it gives them. Send smaller
    instructions, or remove others first. ``code`` is the Session's refusal code, when the host
    supplies one.
    """

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class SessionEncryptionMismatchError(RuntimeError):
    """A part of the request is not in the encryption form of its Session; nothing was applied.

    An encrypted Session takes content only in its encrypted form, and a Session that is not
    encrypted takes it only in plain form. Send the part in the Session's form. A host sends it
    as the code ``encryption_mismatch``. This error is experimental: a minor release can change it.
    """

    code: Final = "encryption_mismatch"
    """Always ``"encryption_mismatch"``, the code a host sends for this refusal."""


class SessionEncryptionRequiredError(RuntimeError):
    """This Session must be encrypted and is not; nothing applied.

    The operator requires payload encryption, or the agent's worker runs encrypted Sessions
    only, so start an encrypted Session instead. Where the operator requires the ``full`` mode,
    the host takes no Session. A host sends it as the code ``encryption_required``. This error
    is experimental: a minor release can change it.
    """

    code: Final = "encryption_required"
    """Always ``"encryption_required"``, the code a host sends for this refusal."""


class SessionCallbackSettledError(RuntimeError):
    """The callback was already resolved or cancelled, so this answer changed nothing.

    Another attachment may have answered first. The answer is not applied.
    """


class SessionCallbackRejectedError(RuntimeError):
    """The Session refused this answer and applied nothing.

    The callback stays open, so answer it again with a corrected result under the same
    callback ID.
    """


type SessionMessageRejectedCode = Literal[
    "upload_not_found",
    "upload_expired",
    "upload_not_uploaded",
    "upload_blocked",
    "upload_scan_failed",
    "upload_link_invalid",
    "upload_metadata_mismatch",
    "session_file_not_found",
]
"""Why a host refused a message, before committing it.

Hosts set one of these as ``SessionMessageRejectedError.code``. Clients must still
accept codes outside this set: a newer host can add one.
"""


class SessionMessageRejectedError(RuntimeError):
    """The Session refused this message and committed nothing.

    Send a corrected message with a new idempotency key.

    Args:
        message: The refusal reason.
        code: A machine-readable refusal code, when the host supplies one. Hosts
            may add codes, so treat an unknown code like an absent one.
        upload_id: The uploaded file the refusal concerns, when known.
    """

    def __init__(
        self,
        message: str,
        *,
        code: SessionMessageRejectedCode | str | None = None,
        upload_id: UUID | None = None,
    ) -> None:
        super().__init__(message)
        self.code: SessionMessageRejectedCode | str | None = code
        """A machine-readable refusal code, when the host supplies one."""
        self.upload_id = upload_id
        """The uploaded file the refusal concerns, when known."""

    @classmethod
    def from_rejection(cls, rejection: "SessionMessageRejection") -> Self:
        return cls(rejection.message, code=rejection.code, upload_id=rejection.upload_id)

    def rejection(self) -> "SessionMessageRejection":
        """This refusal as every binding sends it."""
        return SessionMessageRejection(message=str(self), code=self.code, upload_id=self.upload_id)


class SessionMessageRejection(SessionModel):
    """A message refusal on the wire: the fields of ``SessionMessageRejectedError``."""

    message: str
    # Open: a newer host may send a code this reader does not know yet; it is kept as sent.
    code: SessionMessageRejectedCode | str | None = None
    upload_id: UUID | None = None


type SessionConfigRejectedCode = Literal[
    "immutable_field", "context_does_not_fit", "invalid_workdir", "invalid_config"
]
"""Why a Session refused a configuration write, or a fork its ``agent_config``, before
applying any of it.

``immutable_field``: the running Session cannot change a field, named in
``SessionConfigRejectedError.fields``. ``context_does_not_fit``: the Session's context
cannot move to the new model; Core refuses before anything is applied.
``invalid_workdir``: a write that moves the Session, or a fork, names a ``workdir`` that is
not an absolute path to a directory. ``invalid_config``: a fork's ``agent_config`` leaves a
configuration that cannot run, such as a model setting outside what the model allows, or
instructions and tools that leave no room under the compaction threshold; a configuration
write refuses such a configuration as invalid input instead.
Clients must still accept codes outside this set: a newer host can add one.
"""


class SessionConfigRejectedError(RuntimeError):
    """The Session refused this configuration and applied nothing.

    A refused write applies nothing, so do not retry it unchanged. Images in
    history becoming placeholders for a model without image input is not a refusal: the
    write applies and the Session reports it afterwards.

    Args:
        message: The refusal reason.
        code: A machine-readable refusal code. Hosts may add codes, so treat an unknown
            code as a refusal without further detail: nothing was applied.
        fields: The refused `AgentHarnessState` fields, when the refusal concerns fields.
    """

    def __init__(
        self,
        message: str,
        *,
        code: SessionConfigRejectedCode | str,
        fields: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.code: SessionConfigRejectedCode | str = code
        """A machine-readable refusal code."""
        self.fields: tuple[str, ...] = fields
        """The refused `AgentHarnessState` fields, when the refusal concerns fields."""


type SessionRewindRejectedCode = Literal[
    "unknown_entry",
    "not_a_user_message",
    "before_compaction",
    "not_in_model_context",
]
"""Why a Session rejected an in-place rewind, before changing anything.

``unknown_entry``: the Session has no history entry with that ID. ``not_a_user_message``: the
entry is not a user message. ``before_compaction``: the entry comes before the Session's latest
compaction, which rebuilt the model context. ``not_in_model_context``: the user messages of the
history cannot be lined up with the ones the model context holds.
Clients must still accept codes outside this set: a newer host can add one.
"""


class SessionRewindRejectedError(RuntimeError):
    """The Session rejected the rewind to this entry, and this call changed nothing.

    Retrying does not help. A busy Session raises `SessionBusyError` instead: retry once its
    work ends. A retry without the idempotency key of a rewind that already happened, as one
    that raised `SessionRewindPendingError`, gets `unknown_entry`: the rewind removed the entry.
    Retry with the same key to get its answer.

    Args:
        message: The rejection reason.
        code: A machine-readable rejection code. Hosts may add codes, so treat an unknown code
            as a rejection without further detail.
    """

    def __init__(self, message: str, *, code: SessionRewindRejectedCode | str) -> None:
        super().__init__(message)
        self.code: SessionRewindRejectedCode | str = code
        """A machine-readable rejection code."""


type DurableSessionForkRejectedCode = Annotated[
    Literal[
        "source_build_unsupported",
        "history_unavailable",
        "encrypted_source",
        "session_inputs_unavailable",
        "history_too_large",
    ],
    Field(json_schema_extra=EXPERIMENTAL),
]
"""Experimental: a minor release may change or remove them. The codes of
`SessionForkRejectedCode` only a Session on the Agents API raises."""
type SessionForkRejectedCode = (
    Literal[
        "unknown_turn",
        "turn_not_ended",
        "before_compaction",
        "not_in_model_context",
        "keyed_instructions",
    ]
    | DurableSessionForkRejectedCode
)
"""Why a Session refused to be forked, before creating anything.

Some codes come only from a Session that runs in this process, others only from a Session on
the Agents API.

``unknown_turn``: the source has no Turn with ``after_turn_id``. ``turn_not_ended``: the
Turn named by ``after_turn_id`` has not ended. For a deployed agent's Session, a Turn that its
dead run left open counts as ended, and a Turn whose events were not all stored before its run
died answers ``turn_not_ended``. ``before_compaction`` (in this process only): the Turn comes
before the source's latest compaction, which merged every earlier Turn into one; the Turn the
compaction ran during, or, if it ran between Turns, the last ended Turn, can still be named.
``not_in_model_context`` (in this process only): the source cannot place the Turn in its model
context for a reason no other code names. ``keyed_instructions``: raised only by
``mistralai-vibe-harness`` 0.1.40 and earlier (``mistralai-agents`` 1.3.0rc1 and earlier), whose
fork in this process refused a source with keyed instructions. A fork in this process keeps the
source's live keyed instructions, under their keys.
``source_build_unsupported`` (Agents API only): the source's agent was deployed with a
``mistralai-agents`` version too old to open a fork, or without a ``uv.lock`` that pins it; only
Sessions started after the agent is redeployed or restarted on a newer version, with a
``uv.lock`` that pins it, can be forked.
``history_unavailable`` (Agents API only): the source has no subagent policy, and its fork would
open without its history: its agent is a deployed agent whose ``mistralai-agents`` version is
before 1.3.0rc1 or unknown, an agent without code, or a builtin agent that does not restore it.
A Session with a subagent policy needs only the version that ``source_build_unsupported`` asks
for.
``encrypted_source`` (Agents API only): the source's content is encrypted. A fork keeps
its source's encryption: a source without encrypted content forks into a Session without it,
whatever key the client holds.
``session_inputs_unavailable`` (Agents API only): the source's agent declares session
inputs, which are never stored, so a fork cannot be given them.
``history_too_large`` (Agents API only): the source's stored history, counted whole and not
only through the cut, is over the size limit, in stored rows or bytes, that the operator of the
Agents API sets. Under that limit a fork copies every row through the cut, and when that
history is longer than the fork's model reads back, the model starts from its latest entries
with a notice.
The five codes of the Agents API are experimental: a minor release can change them.
Treat a code outside this set as a refusal that created nothing.
"""


class SessionForkRejectedError(RuntimeError):
    """The Session cannot be forked there, and this call created nothing.

    In this process, a fork without ``after_turn_id`` raises `SessionBusyError` (a
    `SessionTurnActiveError` that names the running Turn) instead while a compaction during that
    Turn has merged the ended Turns with it, or while the source's history was saved before Turns
    were labelled: once the Turn ends, the same request copies through it. For a deployed agent's
    Session, the Agents API's fork route answers 429 ``session_busy`` while the source is still
    starting, while the events of its latest Turn are still being stored, or while the fork has not
    opened yet: retry with the same idempotency key. An
    ``agent_config`` the fork cannot apply raises `SessionConfigRejectedError`, and a
    subagent's Session raises `ChildSessionProcedureRefusedError`.

    Args:
        message: The refusal reason.
        code: A machine-readable refusal code. A code added after your SDK version is still a
            refusal that created nothing.
    """

    def __init__(self, message: str, *, code: SessionForkRejectedCode | str) -> None:
        super().__init__(message)
        self.code: SessionForkRejectedCode | str = code
        """A machine-readable refusal code."""


TOOL_CALL_REFUSED: Final = "tool_call_refused"
TOOL_CALL_NEEDS_APPROVAL: Final = "tool_call_needs_approval"

type SessionToolCallRejectedCode = Annotated[
    Literal["tool_call_refused", "tool_call_needs_approval"],
    Field(json_schema_extra=EXPERIMENTAL),
]
"""Experimental: a minor release may change or remove them. Why a Session refused an app's tool
call, before the tool ran.

``tool_call_refused``: the Session has no plugin tool by that name that an app may call, or its
permission policy denies the call. ``tool_call_needs_approval``: its permission policy would ask
before the call, and no one approves a call outside a Turn; ask for the action in a Turn, where
the model's own call of the tool can be approved.
Accept codes outside this set too, and treat an unknown code as a refusal without further detail.
"""


class SessionToolCallRejectedError(RuntimeError):
    """Experimental: the Session refused an app's tool call, and the tool did not run.

    Args:
        message: The refusal reason.
        code: A machine-readable refusal code. Hosts may add codes, so treat an unknown code
            as a refusal without further detail.
    """

    def __init__(self, message: str, *, code: SessionToolCallRejectedCode | str) -> None:
        super().__init__(message)
        self.code: SessionToolCallRejectedCode | str = code
        """A machine-readable refusal code."""


class SessionRewindPendingError(RuntimeError):
    """The Session saved the rewind, but cannot answer it yet.

    The rewind has happened and will not be undone: the model context no longer holds the
    message, but the Session has not published its updates, so its history still shows the
    removed entries and no answer can be built from it. Retry the rewind: a retry publishes
    the updates first. With the same idempotency key it then returns the first answer;
    without a key, once the updates are published, it refuses with `unknown_entry`, since the
    message is gone, and the Session shows the rewind (while they still cannot be published,
    a keyless retry is busy: it did nothing, and the first rewind stands). Unlike
    `SessionBusyError`, which means the rewind did not happen, a client that restores files
    after a rewind restores them on this error too.
    """


class SessionCompactionFailedError(RuntimeError):
    """The compaction ended without a usable summary; the model context is unchanged.

    The Session's history records a failed compaction that sent a summary request; one Core
    refused to plan sent nothing and records none. ``error`` is why it failed;
    ``error.retryable`` says whether the same request may succeed.
    """

    def __init__(self, error: ProtocolError) -> None:
        super().__init__(f"Context compaction failed: {error.message}")
        self.error = error


type BackgroundProcessErrorCode = Literal[
    "process_not_found",
    "invalid_cursor",
    "process_output_unavailable",
    "process_unavailable",
]


class SessionBackgroundProcessError(RuntimeError):
    """A background process procedure failed for the process it names.

    ``code`` says why:

    - ``process_not_found``: the Session has no process with this ID. It may never have existed,
      belong to another Session, or have been dropped from the list. A Session with background
      processes turned off has none.
    - ``invalid_cursor``: ``after_cursor`` is not a valid cursor for this stream.
    - ``process_output_unavailable``: the Runtime no longer keeps the process's output, or never
      could read it, for example for an ``orphaned`` process.
    - ``process_unavailable``: the Runtime lists the process as running but cannot reach it,
      or the process server did not answer; the call can be retried. After a lost sandbox the
      process is now ``orphaned``; with background processes turned off it is left as it is.

    Clients must still accept codes outside this set: a newer host can add one.
    """

    def __init__(
        self, code: BackgroundProcessErrorCode | str, message: str, *, process_id: str
    ) -> None:
        super().__init__(message)
        self.code: BackgroundProcessErrorCode | str = code
        self.process_id = process_id


class SessionEventStreamLostError(RuntimeError):
    """The event stream broke and the transport could not resume it.

    A lost stream changes nothing on the server: the Session and its active
    Turn may still be running. `after_event_id` is the last event the client
    received. Call `SessionClient.events()` on the same client to resume after
    it, or `SessionClient.read_session()` to read the current state.
    """

    def __init__(
        self,
        *,
        session_id: str,
        after_event_id: str | None,
        reason: str,
        reattach_hint: str | None = None,
    ) -> None:
        self.session_id = session_id
        self.after_event_id = after_event_id
        self.reason = reason
        hint = reattach_hint or (
            "call SessionClient.events() on this client to resume after the last received "
            "event, or SessionClient.read_session() to read the current state"
        )
        super().__init__(
            f"Lost the event stream of Session {session_id}: {reason}. Nothing was "
            "interrupted: the Session and its active Turn may still be running. To follow it "
            f"again, {hint}. Last received event: {after_event_id!r}."
        )


@runtime_checkable
class SessionTransport(Protocol):
    """Send typed Session procedures and read one session's ordered event stream."""

    async def request[ResultT: SessionModel](
        self,
        method: str,
        params: SessionModel,
        result_type: type[ResultT],
    ) -> ResultT: ...

    def read_events(self, params: EventsReadParams) -> AsyncIterator[ClientTransportStreamItem]: ...

    def watch_callbacks_tree(
        self, params: CallbacksTreeParams
    ) -> AsyncIterator[CallbacksTreeResponse]:
        """Follow `app_server/session/callbacks/tree`: the full list now, then again on each change.

        Transports that cannot follow the list raise `UnsupportedSessionProcedureError`.
        """
        raise UnsupportedSessionProcedureError(
            method="app_server/session/callbacks/tree",
            backend=type(self).__name__,
            reason="this transport cannot follow the callbacks of a Session tree",
        )

    def read_background_process_output(
        self, params: BackgroundProcessOutputParams
    ) -> AsyncIterator[BackgroundProcessOutputChunk]:
        """Follow `app_server/session/backgroundProcess/output`: past output, then new output.

        The stream ends after the chunk whose `ended` is true. If the Session closes first, the
        stream raises `SessionTerminatedError`; read the Session for how the process ended, or
        follow again from the last `cursor` received. Transports that cannot stream process
        output raise `UnsupportedSessionProcedureError`.

        Experimental: a minor release may change or remove it.
        """
        raise UnsupportedSessionProcedureError(
            method="app_server/session/backgroundProcess/output",
            backend=type(self).__name__,
            reason="this transport cannot stream background process output",
        )

    async def close(self) -> None: ...


__all__ = [
    "BackgroundProcessErrorCode",
    "CHILD_SESSION_OWN_PROCEDURES",
    "CHILD_SESSION_PUBLIC_ACCESS",
    "ChildSessionProcedureRefusedError",
    "SessionBackgroundProcessError",
    "SessionBusyError",
    "SessionCallbackRejectedError",
    "SessionCallbackSettledError",
    "SessionCompactionFailedError",
    "SessionConfigRejectedCode",
    "SessionConfigRejectedError",
    "SessionEncryptionMismatchError",
    "SessionEncryptionRequiredError",
    "SessionEventStreamLostError",
    "SessionForkRejectedCode",
    "SessionForkRejectedError",
    "SessionIdempotencyConflictError",
    "SessionMessageRejectedCode",
    "SessionMessageRejectedError",
    "SessionMessageRejection",
    "SessionRewindPendingError",
    "SessionRewindRejectedCode",
    "SessionRewindRejectedError",
    "SessionTerminatedError",
    "SessionToolCallRejectedCode",
    "SessionToolCallRejectedError",
    "SessionTransport",
    "SessionTurnActiveError",
    "SessionTurnConflictError",
    "UnsupportedSessionProcedureError",
]
