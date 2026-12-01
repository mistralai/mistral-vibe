"""Run the tools the app server provides through the Session API.

Vibe's own tools and the tools a client provides are run by the app server, not
by the runtime. On the Session API path the app server declares them in
``AgentConfig.tools`` and answers each call, which the runtime asks for with a
``client_tool`` callback. ``SessionToolBridge`` does both for one root Session
and its subagents, through two ports: writing the tools and answering a
callback. It runs a call with the same tool code as the direct path, which
gets it from the local runtime's provided-tool executor instead.

A call that is already open when the bridge first reads a Session (the root,
or a subagent it did not see start) was not started by this bridge: a process that stopped, or this Session's previous
opening in this process, may have run it, and nothing tells whether it did. So
it is answered ``interrupted`` and never run. That can also refuse a call
opened in the instant before that read and never run, which is the safe side:
a tool never runs twice.

The root Session's question to the user (``ui.ask_user_question``) is the one
call the bridge leaves open: the user answers it, through the question the
client shows, and a question left open by a stopped process is asked again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import suppress
import logging
from typing import TYPE_CHECKING, Literal

from pydantic import JsonValue

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CallbackOpenedEvent,
    CallbackResolvedEvent,
    CallbackResult,
    ClientToolCallback,
    Event,
    ProtocolError,
    SessionCallback,
    TextContentBlock,
    ToolDefinition,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    SessionReadParams,
    SessionReadResponse,
)
from mistralai_vibe_local_harness.session_api.app_server.session.transport import (
    SessionCallbackRejectedError,
    SessionCallbackSettledError,
    SessionTerminatedError,
    SessionTurnConflictError,
    UnsupportedSessionProcedureError,
)
from mistralai_vibe_local_harness.vibe import HarnessSessionNotFoundError
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    SUBAGENT_REGISTERED,
    VibeExtensionEvent,
)
from vibe.app_server._provided_tools import USER_QUESTION
from vibe.app_server._session_api_streams import SessionApiStreams
from vibe.app_server._tool_calls import (
    SessionToolRunner,
    ToolCall,
    ToolFailed,
    ToolOutcome,
    ToolSucceeded,
)

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.protocol import RustToolGroupDefinition
    from mistralai_vibe_local_harness.vibe._session_api_transport import (
        LocalSessionApiTransport,
    )
    from vibe.app_server._target_session_transport import TargetSessionApiTransport

logger = logging.getLogger(__name__)

INTERRUPTED = "interrupted"
"""The error code of a call a stopped process left open; it was not run again."""

UNAVAILABLE = "client_tool_unavailable"
"""The error code of a call to a tool no client of this process provides."""

INVALID_CALL = "invalid_arguments"
"""The error code of a callback that names no Turn or whose input is not an object."""


_RETRY_SECONDS = 1.0
_RETRY_MAX_SECONDS = 30.0
_ANSWER_ATTEMPTS = 10
"""How many times a refused answer is sent before it is given up: about 3 minutes."""

_FINAL_ANSWER_ERRORS = (
    SessionCallbackRejectedError,
    SessionTerminatedError,
    UnsupportedSessionProcedureError,
    HarnessSessionNotFoundError,
)
"""Refusals no later attempt can change: the answer does not fit the callback, or
its Session is gone or no longer one of this tree."""

type ToolWriter = Callable[[Sequence[ToolDefinition]], Awaitable[None]]
"""Replaces the app server's tools in the Session's ``AgentConfig.tools``."""

type CallbackAnswerer = Callable[[str, CallbackResult], Awaitable[None]]
"""Answers a callback of a Session of the tree, by Session ID."""


_MODEL_ACCESS: dict[str, Literal["programmatic", "direct", "both"]] = {
    "programmatic": "programmatic",
    "direct": "direct",
    "direct_and_programmatic": "both",
}


def tool_definitions(groups: Iterable[RustToolGroupDefinition]) -> list[ToolDefinition]:
    """The ``AgentConfig.tools`` that offer ``groups``, one entry per tool.

    A group's description has no place in ``ToolDefinition`` and is left out.
    """
    return [
        ToolDefinition.model_validate({
            "namespace": group.name,
            "name": tool.name,
            "description": tool.description,
            "input_schema": tool.input_schema,
            "output_schema": tool.output_schema or {},
            "model_access": _MODEL_ACCESS[tool.exposure],
        })
        for group in groups
        for tool in group.tools
    ]


class SessionToolBridge:
    """Declares the app server's tools for one root Session and runs their calls.

    The app server declares every tool of its Sessions, so every ``client_tool``
    callback is its own to answer, except the root Session's questions to the
    user (``USER_QUESTION``), which the user answers. ``owns`` tells whether
    this process provides a namespace: a call to one it does not, such as a
    group an earlier process declared, fails as ``client_tool_unavailable``
    rather than waiting.
    """

    def __init__(
        self,
        *,
        root_session_id: str,
        write_tools: ToolWriter,
        answer: CallbackAnswerer,
        run: SessionToolRunner,
        owns: Callable[[str], bool],
        retry_seconds: float = _RETRY_SECONDS,
    ) -> None:
        self._root_session_id = root_session_id
        self._write_tools = write_tools
        self._answer = answer
        self._run = run
        self._owns = owns
        self._wanted: tuple[ToolDefinition, ...] | None = None
        self._written: tuple[ToolDefinition, ...] | None = None
        self._sync_lock = asyncio.Lock()
        self._calls: dict[str, asyncio.Task[None]] = {}
        self._call_sessions: dict[str, str] = {}
        self._handled: set[str] = set()
        self._retry_seconds = retry_seconds
        self._closed = False
        # Sessions whose open calls at their first read were taken.
        self._known: set[str] = set()

    # Declaring the tools

    def declare(self, tools: Sequence[ToolDefinition]) -> None:
        """Make ``tools`` the app server's tools; ``sync`` writes them."""
        self._wanted = tuple(tools)

    async def sync(self) -> None:
        """Write the declared tools if they changed.

        A running Turn refuses a configuration change, so the tools stay
        pending and a later ``sync``, between Turns, writes them. Any other
        refusal is raised.
        """
        async with self._sync_lock:
            wanted = self._wanted
            if wanted is None or wanted == self._written:
                return
            with suppress(SessionTurnConflictError):
                await self._write_tools(wanted)
                self._written = wanted

    # Answering the calls

    def adopt_open(self, session_id: str, callbacks: Iterable[SessionCallback]) -> None:
        """Answer ``interrupted`` to the calls a stopped process left open."""
        for callback in callbacks:
            if not self._is_ours(session_id, callback):
                continue
            self._start(session_id, callback.id, self._interrupt(session_id, callback))

    def found_open(self, session_id: str, callbacks: Iterable[SessionCallback]) -> None:
        """Take the calls a read of ``session_id`` found open.

        At the first read of a Session the bridge did not see start, they were
        not started by this bridge: see ``adopt_open``. A later read, after a
        lost stream, finds calls opened since, which are run; a call of the
        Session still running whose callback is no longer open closed while
        the stream was lost, and is stopped.
        """
        if session_id in self._known:
            callbacks = list(callbacks)
            still_open = {callback.id for callback in callbacks}
            for callback_id, owner in list(self._call_sessions.items()):
                if owner == session_id and callback_id not in still_open:
                    self.resolved(callback_id)
            for callback in callbacks:
                self.opened(session_id, callback)
            return
        self._known.add(session_id)
        self.adopt_open(session_id, callbacks)

    def registered(self, session_id: str) -> None:
        """Note a subagent the bridge saw start: every call it opens is new."""
        self._known.add(session_id)

    def opened(self, session_id: str, callback: SessionCallback) -> None:
        """Run a call the runtime just asked for, then answer it."""
        if not self._is_ours(session_id, callback):
            return
        self._start(session_id, callback.id, self._call(session_id, callback))

    def resolved(self, callback_id: str) -> None:
        """Stop a call whose callback closed without this bridge's answer."""
        # Closed for good: the ID is never asked again in this process.
        self._handled.discard(callback_id)
        task = self._calls.get(callback_id)
        if task is not None and not task.done():
            task.cancel()

    async def close(self) -> None:
        """Stop the calls still running; their callbacks stay with the runtime."""
        self._closed = True
        tasks = list(self._calls.values())
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task

    def _is_ours(self, session_id: str, callback: SessionCallback) -> bool:
        return (
            isinstance(callback, ClientToolCallback)
            and callback.id not in self._handled
            and not (
                callback.name == USER_QUESTION and session_id == self._root_session_id
            )
        )

    def _start(self, session_id: str, callback_id: str, work: Awaitable[None]) -> None:
        if self._closed:
            return
        self._handled.add(callback_id)
        self._call_sessions[callback_id] = session_id

        async def run() -> None:
            try:
                await work
            finally:
                self._calls.pop(callback_id, None)
                self._call_sessions.pop(callback_id, None)

        self._calls[callback_id] = asyncio.create_task(
            run(), name=f"client-tool-{callback_id}"
        )

    async def _interrupt(self, session_id: str, callback: SessionCallback) -> None:
        await self._send(
            session_id,
            CallbackResult(
                callback_id=callback.id,
                error=ProtocolError(
                    code=INTERRUPTED,
                    message=(
                        "The app stopped while this tool ran, so it may have run; "
                        "it was not run again."
                    ),
                ),
            ),
        )

    async def _call(self, session_id: str, callback: SessionCallback) -> None:
        assert isinstance(callback, ClientToolCallback)
        call = _tool_call(callback)
        if not isinstance(call, ToolFailed) and call.name == USER_QUESTION:
            call = ToolFailed(
                "tool_failed", "Only the main agent can ask the user a question"
            )
        elif not isinstance(call, ToolFailed) and not self._owns(call.group):
            call = ToolFailed(
                UNAVAILABLE, f"No client of this app provides {call.name} anymore"
            )
        if isinstance(call, ToolFailed):
            await self._send(session_id, callback_result(callback.id, call))
            return
        try:
            outcome = await self._run(session_id, call)
        except asyncio.CancelledError:
            # The callback closed: its Turn was interrupted, or the bridge closed.
            raise
        except Exception as error:
            logger.warning("The tool %s failed", call.name, exc_info=True)
            outcome = ToolFailed("tool_failed", f"{call.name} failed: {error}")
        await self._send(session_id, callback_result(callback.id, outcome))

    async def _send(self, session_id: str, result: CallbackResult) -> None:
        """Answer until the runtime takes it, or no attempt can succeed.

        The call already ran, so a refused answer is sent again, after a
        growing wait, rather than run again; the callback closing (``resolved``)
        or the bridge closing cancels it. A refusal no attempt can change, or
        ``_ANSWER_ATTEMPTS`` refusals, give it up: the runtime's callback
        deadline then fails the call.
        """
        delay = self._retry_seconds
        for attempt in range(1, _ANSWER_ATTEMPTS + 1):
            try:
                await self._answer(session_id, result)
                return
            except SessionCallbackSettledError:
                logger.info(
                    "Dropped the answer to callback %s, which already closed",
                    result.callback_id,
                )
                return
            except _FINAL_ANSWER_ERRORS:
                logger.warning(
                    "The runtime refused the answer to callback %s for good",
                    result.callback_id,
                    exc_info=True,
                )
                return
            except Exception:
                if attempt == 1:
                    logger.warning(
                        "Could not answer callback %s; trying again",
                        result.callback_id,
                        exc_info=True,
                    )
            if attempt < _ANSWER_ATTEMPTS:
                await asyncio.sleep(delay)
                delay = min(delay * 2, _RETRY_MAX_SECONDS)
        logger.warning(
            "Gave up answering callback %s after %d attempts",
            result.callback_id,
            _ANSWER_ATTEMPTS,
        )


def _tool_call(callback: ClientToolCallback) -> ToolCall | ToolFailed:
    """The call ``callback`` asks for, or why it cannot run.

    A tool's arguments are an object, absent for a tool that takes none; a
    model call always runs in a Turn, which the goal tools record.
    """
    arguments: Mapping[str, JsonValue]
    match callback.input:
        case None:
            arguments = {}
        case dict():
            arguments = callback.input
        case _:
            return ToolFailed(
                INVALID_CALL, f"The input of {callback.name} is not an object"
            )
    if callback.turn_id is None:
        return ToolFailed(INVALID_CALL, f"The call of {callback.name} names no Turn")
    group, _, tool = callback.name.partition(".")
    return ToolCall(
        invocation_id=callback.id,
        tool_call_id=callback.tool_call_id,
        turn_id=callback.turn_id,
        group=group,
        tool=tool,
        arguments=arguments,
    )


def callback_result(callback_id: str, outcome: ToolOutcome) -> CallbackResult:
    """The answer that gives the runtime ``outcome`` as the tool result.

    It is the result the local runtime's provided-tool executor gives: one text
    block the model reads, the structured output, and the tool's metadata, none
    when it has no key.
    """
    match outcome:
        case ToolSucceeded():
            return CallbackResult(
                callback_id=callback_id,
                output=outcome.output,
                content=[TextContentBlock(text=outcome.text)],
                meta=dict(outcome.meta) if outcome.meta else None,
            )
        case ToolFailed():
            details: JsonValue = outcome.details
            return CallbackResult(
                callback_id=callback_id,
                error=ProtocolError(
                    code=outcome.code, message=outcome.message, details=details
                ),
            )


async def follow_tool_calls(
    bridge: SessionToolBridge,
    transport: LocalSessionApiTransport | TargetSessionApiTransport,
    *,
    prepare: Callable[[], Awaitable[None]],
    retry_seconds: float = _RETRY_SECONDS,
) -> None:
    """Feed ``bridge`` the ``client_tool`` callbacks of a root Session and its subagents.

    Runs until the root Session's stream ends. ``prepare`` runs before each
    read of the Session. A failure (the root's or a subagent's stream lost, a
    subagent that cannot be listed or read) reads the Session again after a
    growing wait: the calls opened since are run, and the bridge
    keeps any call it already started from running twice.
    """
    loop = asyncio.get_running_loop()
    delay = retry_seconds
    logged = False
    while True:
        started = loop.time()
        try:
            await prepare()
            await _follow_once(bridge, transport)
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            # A pass that ran a while was not part of a run of failures.
            if loop.time() - started > _RETRY_MAX_SECONDS:
                delay = retry_seconds
                logged = False
            # Only the first failure of a run, as the Session follower does.
            if not logged:
                logger.warning(
                    "Lost the tool calls of session_id=%s; reading the Session again",
                    transport.session_id,
                    exc_info=True,
                )
            logged = True
        await asyncio.sleep(delay)
        delay = min(delay * 2, _RETRY_MAX_SECONDS)


async def _follow_once(
    bridge: SessionToolBridge,
    transport: LocalSessionApiTransport | TargetSessionApiTransport,
) -> None:
    """Follow the Session from a fresh read until its stream ends or fails."""
    root_id = transport.session_id
    read = await transport.request(
        "app_server/session/read",
        SessionReadParams(session_id=root_id),
        SessionReadResponse,
    )
    # Taken before following, so a failed start still counts the root as read:
    # the next read runs the root's calls opened since instead of refusing them.
    bridge.found_open(root_id, read.state.active_callbacks)
    # Strict: a subagent the feed cannot follow would leave its calls unanswered,
    # so its failure reads the whole Session again.
    streams = SessionApiStreams(transport, strict=True)
    try:
        await streams.start(read.last_event_id)
        for child_id, (child_read, _extensions) in streams.child_reads().items():
            bridge.found_open(child_id, child_read.state.active_callbacks)
        async for session_batch in streams:
            for item in session_batch.batch.events:
                if isinstance(item, VibeExtensionEvent):
                    await _follow_registered(bridge, streams, item)
                    continue
                _apply(bridge, session_batch.session_id, item)
    finally:
        await streams.close()


def _apply(bridge: SessionToolBridge, session_id: str, event: Event) -> None:
    payload = event.payload
    if isinstance(payload, CallbackOpenedEvent):
        bridge.opened(session_id, payload.callback)
    elif isinstance(payload, CallbackResolvedEvent):
        bridge.resolved(payload.callback_id)


async def _follow_registered(
    bridge: SessionToolBridge, streams: SessionApiStreams, item: VibeExtensionEvent
) -> None:
    if item.type != SUBAGENT_REGISTERED:
        return
    child_id = item.data.get("sessionId")
    if not isinstance(child_id, str):
        return
    bridge.registered(child_id)
    child_read = await streams.add_child(child_id)
    if child_read is None:
        return
    bridge.found_open(child_id, child_read[0].state.active_callbacks)


__all__ = [
    "INTERRUPTED",
    "SessionToolBridge",
    "callback_result",
    "follow_tool_calls",
    "tool_definitions",
]
