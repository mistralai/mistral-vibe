"""Which input smart approve judges a call against: the request in force.

``judged_request`` derives it, with the clarification answers that stand, from
what Core holds: the model input the gated call answered, then the input Core
admitted that the model has not seen yet. Nothing is recorded apart from it,
so a reopen, a fork or a rewind reads the same rules over what Core keeps.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
import re
from typing import NamedTuple, cast

from mistralai_vibe_local_harness.protocol import (
    RustContentBlock,
    RustMessage,
    RustTextContentBlock,
    RustToolMessage,
    RustUserMessage,
)
from mistralai_vibe_local_harness.session_protocol import JsonObject
from mistralai_vibe_local_harness.vibe._projection import (
    content_is_injected,
    displayed_user_content,
)
from mistralai_vibe_local_harness.vibe._tool_policy import ToolPolicyFacts

_CLARIFICATION_TOOL_NAME = "ask_user_question"


# How Core renders what it injects as a plain user message: runtime
# notifications (core features/notifications), the output-limit and
# text-tool-call recoveries (features/output_limit_recovery.rs,
# features/text_tool_call_recovery.rs), and the compaction preamble, summary and
# reduced view (features/compaction/context.rs, prompt/default_prompts.json).
_INJECTED_PREFIXES = (
    "Runtime notification:\n",
    "Your previous response was discarded because it reached the output token limit",
    "Your previous response was discarded because it contained a ",
    "You are continuing a trajectory after a context compaction.\n",
    "</previous_user_messages>\n\nHere is a summary of what has happened so far:",
    "<system>Items after the summary",
)
# The first block of an agent's task, message or result: Core's default
# ``agent_messages.header`` (core helpers/agent_message.rs).
_AGENT_MESSAGE_HEADER = re.compile(r"Agent (?:task|message|result) from [^\n]+:\n")


def _is_human_message(message: RustUserMessage) -> bool:
    if message.context or content_is_injected(message.content):
        return False
    first = next(
        (
            block.text
            for block in message.content
            if isinstance(block, RustTextContentBlock)
        ),
        "",
    )
    return not (
        first.startswith(_INJECTED_PREFIXES) or _AGENT_MESSAGE_HEADER.fullmatch(first)
    )


def _may_be_a_request(message: RustUserMessage) -> bool:
    """A human message, or another session's message left for the next turn:
    Core keeps that one as context, and the sender the app server named on
    it decides whether it is a request (see ``_taken``).
    """
    if _is_human_message(message):
        return True
    return bool(
        message.context
        and not content_is_injected(message.content)
        and isinstance(_first_meta(message.content).get(FROM_SESSION_META_KEY), dict)
    )


# What the app server puts on an input's first block. A message from another
# session carries a display marker naming it; a scheduled loop's prompt carries
# its own marker, and the loop's origin: who created it, and for a loop the
# agent created, the id of the message that was the request then.
_DISPLAY_META_KEY = "vibe.userDisplayContent"
_SESSION_MESSAGE_MARKER = "vibe.session_message"
_SCHEDULED_LOOP_MARKER = "vibe.scheduled_loop"
LOOP_ORIGIN_META_KEY = "vibe.loopOrigin"
# The session that sent an input, by its first id, and the role the app server
# gives it: ``{"sessionId": ..., "role": "starter" | "peer" | "relays_user"}``.
# The starter is the session that started this one; ``relays_user`` passes on a
# user's words (a Vibebot thread).
FROM_SESSION_META_KEY = "vibe.fromSession"
# The id the Session gives every input it hands Core, and the one a client
# gives its message: what a loop's ``requestAnchor`` names.
INPUT_ID_META_KEY = "vibe.inputId"
_CLIENT_MESSAGE_ID_META_KEY = "vibe_client_message_id"


@dataclass(frozen=True, slots=True)
class RequestInForce:
    """What smart approve judges a call against.

    ``delegated`` when a parent or starter session wrote it for its user.
    ``anchor`` is the message's id, which a loop the agent creates under it
    saves; ``None`` when the message has none.
    """

    content: tuple[RustContentBlock, ...]
    delegated: bool = False
    anchor: str | None = None

    @property
    def text(self) -> str:
        return content_text(self.content)


class JudgedRequest(NamedTuple):
    """The request in force and the clarification answers that stand with it."""

    request: RequestInForce | None
    answers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _AgentLoopFire:
    """A fire of the loop ``loop_id`` the agent created: it stands for the
    message ``anchor``. ``loop_id`` is ``None`` when the fire names no loop.
    """

    anchor: str
    loop_id: str | None = None


def judged_request(
    messages: Sequence[RustMessage],
    pending: Sequence[RustMessage] = (),
    *,
    from_parent: bool = False,
) -> JudgedRequest:
    """The request in force and its answers.

    ``messages`` is the model input the gated call answered; ``pending`` what
    Core admitted since, in the order it commits it. The request is the latest
    message that sets one. A fire of a loop the agent created stands for the
    message it was anchored on, with the answers of that message's own span
    and those after the fire; when the anchor is gone, as after a rewind past
    it, the request before the fire stays. Answers are those to the
    clarification tool after the request: arbitrary tool results and assistant
    text never are. ``from_parent`` for a subagent: its unmarked messages are
    its parent's.
    """
    sequence = [*messages, *pending]
    end = len(sequence)
    while (found := _latest_request(sequence, end, from_parent)) is not None:
        index, taken = found
        if isinstance(taken, RequestInForce):
            return JudgedRequest(taken, _answers(sequence, index + 1, len(sequence)))
        anchored = _anchored(sequence, index, taken.anchor, from_parent)
        if anchored is not None:
            anchor_index, request = anchored
            return JudgedRequest(
                request,
                _loop_answers(sequence, anchor_index, index, taken, from_parent),
            )
        end = index
    return JudgedRequest(None, ())


def _loop_answers(
    sequence: Sequence[RustMessage],
    anchor_index: int,
    fire_index: int,
    fire: _AgentLoopFire,
    from_parent: bool,
) -> tuple[str, ...]:
    """The answers a loop's fire stands with: those given under its anchor and
    under each of its loop's earlier fires, each span running to the next
    request, then those after this fire. Fires anchored on the same message,
    of this loop or another, do not end a span; only this loop's open one.
    """
    counted: set[int] = set()
    for start in [
        anchor_index,
        *_fires_of(sequence, fire, anchor_index, fire_index, from_parent),
    ]:
        for position in range(start + 1, fire_index):
            other = _taken(sequence[position], from_parent)
            if other is not None and not (
                isinstance(other, _AgentLoopFire) and other.anchor == fire.anchor
            ):
                break
            counted.add(position)
    counted.update(range(fire_index + 1, len(sequence)))
    return tuple(
        text
        for position in sorted(counted)
        if isinstance(message := sequence[position], RustToolMessage)
        and message.name == _CLARIFICATION_TOOL_NAME
        and (text := content_text(message.content))
    )


def _fires_of(
    sequence: Sequence[RustMessage],
    fire: _AgentLoopFire,
    start: int,
    end: int,
    from_parent: bool,
) -> list[int]:
    """The positions of a loop's earlier fires between its anchor and ``end``."""
    return [
        position
        for position in range(start + 1, end)
        if _taken(sequence[position], from_parent) == fire
    ]


def _latest_request(
    sequence: Sequence[RustMessage], end: int, from_parent: bool
) -> tuple[int, RequestInForce | _AgentLoopFire] | None:
    for index in range(end - 1, -1, -1):
        if (taken := _taken(sequence[index], from_parent)) is not None:
            return index, taken
    return None


def _anchored(
    sequence: Sequence[RustMessage], fire: int, anchor: str, from_parent: bool
) -> tuple[int, RequestInForce] | None:
    """The request the message ``anchor`` set, the nearest before the fire."""
    for index in range(fire - 1, -1, -1):
        message = sequence[index]
        if _input_id(message) == anchor:
            taken = _taken(message, from_parent)
            return (index, taken) if isinstance(taken, RequestInForce) else None
    return None


def _taken(
    message: RustMessage, from_parent: bool
) -> RequestInForce | _AgentLoopFire | None:
    """What a message sets: a request, an agent loop's fire, or nothing."""
    shown = _requesters_words(message)
    if not shown:
        return None
    meta = _first_meta(shown)
    request = RequestInForce(
        tuple(shown), delegated=from_parent, anchor=_input_id(message)
    )
    origin = meta.get(LOOP_ORIGIN_META_KEY)
    marker = _display_marker(meta, _SCHEDULED_LOOP_MARKER)
    if isinstance(origin, dict) or marker is not None:
        loop_id = marker.get("loopId") if marker is not None else None
        return _loop_fire(
            request, origin, loop_id if isinstance(loop_id, str) else None
        )
    # Only the receiving app server writes this meta; a client writes display
    # content, so a marker's claim is never read.
    sender = meta.get(FROM_SESSION_META_KEY)
    if isinstance(sender, dict):
        return _sent_by(request, cast(JsonObject, sender))
    if _display_marker(meta, _SESSION_MESSAGE_MARKER) is not None:
        return None
    return request


def _requesters_words(message: RustMessage) -> list[RustContentBlock]:
    """A message that may set a request, read as the user sent it: what a
    ``pre_agent`` hook rewrote or added is not the requester's words, and a
    message a hook wrote whole has none.
    """
    if not isinstance(message, RustUserMessage) or not _may_be_a_request(message):
        return []
    return displayed_user_content(message.content)


def _sent_by(request: RequestInForce, sender: JsonObject) -> RequestInForce | None:
    """A message from the session that started this one is the request as
    delegated; one a session relays from its user is the user's; one from any
    other session, or with no role, sets nothing.
    """
    match sender.get("role"):
        case "starter":
            return replace(request, delegated=True)
        case "relays_user":
            return request
        case _:
            return None


def _loop_fire(
    request: RequestInForce, origin: object, loop_id: str | None
) -> RequestInForce | _AgentLoopFire | None:
    """A loop the user created fires its own prompt as the request; one the
    agent created stands for its anchor. With neither, as a loop an older
    build created, the fire sets nothing.
    """
    if not isinstance(origin, dict):
        return None
    origin = cast(JsonObject, origin)
    if origin.get("createdBy") == "user":
        return request
    anchor = origin.get("requestAnchor")
    if origin.get("createdBy") == "agent" and isinstance(anchor, str) and anchor:
        return _AgentLoopFire(anchor, loop_id)
    return None


def _answers(sequence: Sequence[RustMessage], start: int, end: int) -> tuple[str, ...]:
    return tuple(
        text
        for message in sequence[start:end]
        if isinstance(message, RustToolMessage)
        and message.name == _CLARIFICATION_TOOL_NAME
        and (text := content_text(message.content))
    )


def _input_id(message: RustMessage) -> str | None:
    """The message's id: the one the Session gave it, else its client's."""
    if not isinstance(message, RustUserMessage):
        return None
    for key in (INPUT_ID_META_KEY, _CLIENT_MESSAGE_ID_META_KEY):
        for block in message.content:
            value = block.meta.get(key) if isinstance(block.meta, dict) else None
            if isinstance(value, str) and value:
                return value
    return None


def _first_meta(content: Sequence[RustContentBlock]) -> JsonObject:
    meta = content[0].meta if content else None
    return meta if isinstance(meta, dict) else {}


def _display_marker(meta: JsonObject, marker_type: str) -> JsonObject | None:
    display = meta.get(_DISPLAY_META_KEY)
    blocks = display.get("content") if isinstance(display, dict) else None
    if not isinstance(blocks, list):
        return None
    return next(
        (
            block
            for block in blocks
            if isinstance(block, dict) and block.get("type") == marker_type
        ),
        None,
    )


def content_text(content: Sequence[object]) -> str:
    return "\n".join(
        block.text for block in content if isinstance(block, RustTextContentBlock)
    )


def conversation_facts(judged: JudgedRequest) -> ToolPolicyFacts:
    """The tool policy's facts for a judged request (see ``judged_request``)."""
    request = judged.request
    return ToolPolicyFacts(
        last_user_message=(request.text or None) if request is not None else None,
        answers_since_user_message=judged.answers,
        delegated=request is not None and request.delegated,
    )


__all__ = [
    "FROM_SESSION_META_KEY",
    "INPUT_ID_META_KEY",
    "LOOP_ORIGIN_META_KEY",
    "JudgedRequest",
    "RequestInForce",
    "conversation_facts",
    "judged_request",
]
