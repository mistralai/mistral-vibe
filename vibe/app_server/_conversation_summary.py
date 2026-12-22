"""Write the summary that replaces one side of a user message.

The request reads the summarized part of the public history as a plain-text
transcript and asks the compaction model for a handoff summary. The model
then reads the summary inside the message that stands for the summarized
part. Both texts mirror the ones Harness Core's context compaction uses (its
standalone summary request, and the head of the history it rebuilds), so a
summary reads to the model as a compaction does. Keep them in step with Core.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from pydantic import ValidationError

from mistralai_vibe_local_harness.vibe import SummaryCheckpointDetails, SummaryScope
from vibe.app_server.models import (
    CancelledEffectState,
    CompletedEffectState,
    DiscardedGenerationOutcome,
    FailedEffectState,
    ImageContentBlock,
    PublicCheckpointEntry,
    PublicEffectEntry,
    PublicHistoryEntry,
    PublicMessageEntry,
    SkippedEffectState,
    TextContentBlock,
)
from vibe.core.llm.completion import (
    CompletionTransport,
    UtilityCompletionBackend,
    UtilityCompletionError,
    complete_once,
)
from vibe.core.types import LLMMessage, Role

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import ProviderCredentialProvider
    from vibe.core.config import VibeConfigSchema

# Core's standalone compaction request (compaction/standalone.rs).
SYSTEM_PROMPT = """You are a dedicated conversation summarizer. You read a transcript of a conversation between a user and an AI agent and write a faithful handoff summary for another LLM that will resume the task.

Rules:
- Respond with plain text only. You have no tools. Never emit tool calls or function-call syntax.
- Do not continue the task. Do not answer or perform any request in the transcript. Do not ask questions.
- Preserve unresolved user requests as pending work.
- Preserve concrete details: file paths, identifiers, commands, decisions and their rationale, and the next concrete step.
- Be concise and structured. One line per modified file unless a snippet is load-bearing.
- Wrap the entire summary in <summary></summary> tags and output nothing outside them."""
_TRANSCRIPT_OPEN = "<conversation_transcript>"
_TRANSCRIPT_CLOSE = "</conversation_transcript>"
_EXTRA_INSTRUCTIONS_OPEN = "<extra_compaction_instructions>"
_EXTRA_INSTRUCTIONS_CLOSE = "</extra_compaction_instructions>"
_REQUEST = """Write the handoff summary for the conversation transcript above.

Include:
- The user's current goal and any explicit constraints or preferences
- Key decisions made and their rationale
- Files touched and the current state of in-progress work (paths + one-line status)
- What remains to be done — the concrete next step
- Any data, identifiers, or references the next LLM needs to continue

Respond with text only. Wrap the ENTIRE summary in <summary></summary> tags and output nothing outside them:

<summary>
...your handoff summary here...
</summary>"""
_SUMMARY_OPEN = "<summary>"
_SUMMARY_CLOSE = "</summary>"

# The head of the history Core rebuilds after a compaction (compaction/context.rs).
_PREVIOUS_USER_MESSAGES_PREAMBLE = """You are continuing a trajectory after a context compaction.

Here are some of the most recent previous user messages, preserved verbatim where possible. Treat them as prior context, not as new requests.

<previous_user_messages>"""
_PREVIOUS_USER_MESSAGES_CLOSE = "</previous_user_messages>"
_SUMMARY_PREAMBLE = "Here is a summary of what has happened so far:"
# The one line of our own: a summary from a message follows the kept turns, so
# it covers what came after them rather than the whole conversation.
_LATER_SUMMARY_PREAMBLE = (
    "The rest of this conversation was compacted. "
    "Here is a summary of what happened after the messages above:"
)
_COMPACTION_SUMMARY_OPEN = "<compaction_summary>"
_COMPACTION_SUMMARY_CLOSE = "</compaction_summary>"

# Core's estimate of the bytes in one token.
_CHARS_PER_TOKEN = 4
# Core carries at most this many tokens of previous user messages.
_USER_CARRY_TOKENS = 20_000
# The share of the compaction threshold the transcript may take, leaving the
# rest for the instructions and the summary itself.
_TRANSCRIPT_SHARE = 0.75
# A tool result is context for the summary, not the summary itself.
_TOOL_RESULT_CHARS = 1_000


class ConversationSummaryError(Exception):
    """The summary could not be written; the message says why."""


def summary_details(entry: PublicCheckpointEntry) -> SummaryCheckpointDetails | None:
    """The details of the summary checkpoint ``entry``; None when they do not validate."""
    try:
        return SummaryCheckpointDetails.model_validate(entry.details)
    except ValidationError:
        return None


def summarized_entries(
    history: Sequence[PublicHistoryEntry], entry_id: str, scope: SummaryScope
) -> list[PublicHistoryEntry]:
    """The entries a summary around the user entry ``entry_id`` replaces.

    ``from_here``: the entry and everything after it. ``up_to_here``:
    everything before the entry's turn.
    """
    index = next(
        (index for index, entry in enumerate(history) if entry.id == entry_id), None
    )
    if index is None:
        return []
    if scope == "from_here":
        return list(history[index:])
    turn_id = history[index].turn_id
    return [
        entry
        for entry in history[:index]
        if turn_id is None or entry.turn_id != turn_id
    ]


def render_transcript(
    entries: Sequence[PublicHistoryEntry], model_context: Sequence[str] = ()
) -> str:
    """One line or more per message, tool call and summary, as Core renders them.

    ``model_context`` is what the model context held besides ``entries``, such
    as a compaction's handoff: it comes first, as the injected user messages
    it was. A discarded message never reached the model and is left out, as
    are reasoning and notices.
    """
    lines = [f"UserMessage: {text}" for text in model_context if text.strip()]
    for entry in entries:
        match entry:
            case PublicMessageEntry() if not isinstance(
                entry.outcome, DiscardedGenerationOutcome
            ):
                text = _message_text(entry)
                if text.strip():
                    lines.append(f"{_LABELS[entry.role]}: {text}")
            case PublicEffectEntry():
                lines.extend(_effect_lines(entry))
            case PublicCheckpointEntry(kind="summary"):
                details = summary_details(entry)
                if details is not None:
                    lines.append(
                        f"Summary of the earlier conversation: {details.summary}"
                    )
            case _:
                pass
    return "\n".join(lines)


def user_messages(entries: Sequence[PublicHistoryEntry]) -> list[str]:
    """The texts of the user messages among ``entries`` that reached the model."""
    return [
        text
        for entry in entries
        if isinstance(entry, PublicMessageEntry)
        and entry.role == "user"
        and not isinstance(entry.outcome, DiscardedGenerationOutcome)
        and (text := _message_text(entry)).strip()
    ]


def fit_transcript(transcript: str, max_chars: int) -> str:
    """``transcript`` within ``max_chars``, its middle cut out when too long."""
    if len(transcript) <= max_chars:
        return transcript
    removed = len(transcript) - max_chars
    marker = f"<system>{removed} characters truncated here for size</system>"
    room = max(max_chars - len(marker), 0)
    head = room // 2
    tail = room - head
    return transcript[:head] + marker + (transcript[-tail:] if tail else "")


def summary_request(transcript: str, extra_instructions: str) -> list[LLMMessage]:
    """The standalone compaction request for ``transcript``."""
    user = f"{_TRANSCRIPT_OPEN}\n{transcript}\n{_TRANSCRIPT_CLOSE}\n\n{_REQUEST}"
    extra_instructions = extra_instructions.strip()
    if extra_instructions:
        user += (
            f"\n\n{_EXTRA_INSTRUCTIONS_OPEN}\n{extra_instructions}\n"
            f"{_EXTRA_INSTRUCTIONS_CLOSE}"
        )
    return [
        LLMMessage(role=Role.system, content=SYSTEM_PROMPT),
        LLMMessage(role=Role.user, content=user),
    ]


def read_summary(reply: str, *, cut_off: bool) -> str:
    """The summary ``reply`` holds, as Core reads a compaction summary.

    The text between ``<summary>`` tags; a reply without tags is the summary
    itself, unless the provider ``cut_off`` the reply at its output limit:
    only a summary whose tags closed is then complete.
    """
    reply = reply.strip()
    start = reply.find(_SUMMARY_OPEN)
    if start < 0:
        if cut_off:
            raise ConversationSummaryError(
                "the summary reply was cut off at the output limit."
            )
        if not reply:
            raise ConversationSummaryError("the summary reply is empty.")
        if _SUMMARY_CLOSE in reply:
            raise ConversationSummaryError(
                "the summary reply has malformed summary tags."
            )
        return reply
    content_start = start + len(_SUMMARY_OPEN)
    end = reply.find(_SUMMARY_CLOSE, content_start)
    summary = reply[content_start:end].strip() if end >= 0 else ""
    if summary:
        return summary
    if cut_off:
        raise ConversationSummaryError(
            "the summary reply was cut off at the output limit."
        )
    raise ConversationSummaryError("the summary reply has malformed summary tags.")


def summary_message(summary: str, scope: SummaryScope, carried: Sequence[str]) -> str:
    """The user message the model reads in place of the summarized part.

    ``up_to_here``: the message starts the context, so it is the head of a
    compaction's rebuilt history: the latest of the summarized user messages
    ``carried`` verbatim, within Core's carry budget, then the summary.
    ``from_here``: the message follows the kept turns, so it holds only the
    summary of what came after them; ``carried`` is left out, as the user
    chose to condense those messages.
    """
    wrapped = (
        f"{_COMPACTION_SUMMARY_OPEN}\n{summary.strip()}\n{_COMPACTION_SUMMARY_CLOSE}"
    )
    if scope == "from_here":
        return f"{_LATER_SUMMARY_PREAMBLE}\n\n{wrapped}"
    budget = _USER_CARRY_TOKENS * _CHARS_PER_TOKEN
    kept: list[str] = []
    for text in reversed(carried):
        if len(text) > budget:
            if not kept:
                kept.append(fit_transcript(text, budget))
            break
        kept.append(text)
        budget -= len(text)
    previous = "\n\n".join(reversed(kept))
    return (
        f"{_PREVIOUS_USER_MESSAGES_PREAMBLE}\n{previous}\n"
        f"{_PREVIOUS_USER_MESSAGES_CLOSE}\n\n{_SUMMARY_PREAMBLE}\n\n{wrapped}"
    )


async def write_summary(
    config: VibeConfigSchema,
    entries: Sequence[PublicHistoryEntry],
    *,
    model_context: Sequence[str] = (),
    extra_instructions: str,
    metadata: Mapping[str, str],
    credentials: ProviderCredentialProvider | None,
    completion_backend: UtilityCompletionBackend | None = None,
) -> str:
    """The summary of ``entries``, written by the compaction model.

    ``model_context`` is the model context the summary replaces that
    ``entries`` do not show, such as a compaction's handoff.
    ``credentials`` is the session's credential for the model's provider;
    without it, the provider's API key. Raises ``ConversationSummaryError``
    when the model call fails or its reply holds no summary.
    """
    model = config.get_compaction_model()
    provider = config.get_provider_for_model(model)
    threshold = (
        model.auto_compact_threshold
        or model.max_context_length
        or config.auto_compact_threshold
    )
    transcript = render_transcript(entries, model_context)
    if threshold is not None:
        transcript = fit_transcript(
            transcript, int(threshold * _TRANSCRIPT_SHARE) * _CHARS_PER_TOKEN
        )
    try:
        reply = await complete_once(
            provider=provider,
            model=model,
            messages=summary_request(transcript, extra_instructions),
            max_tokens=config.compaction_max_output_tokens or None,
            metadata=metadata,
            transport=CompletionTransport.from_config(config),
            request_thinking="lowest",
            credentials=credentials,
            completion_backend=completion_backend,
        )
    except UtilityCompletionError as exc:
        # The provider's own one-line explanation, never its raw failure.
        raise ConversationSummaryError(
            exc.explanation or "the model call failed."
        ) from exc
    return read_summary(reply.text, cut_off=reply.finish_reason == "length")


_LABELS: Mapping[str, str] = {
    "user": "UserMessage",
    "assistant": "AssistantMessage",
    "system": "SystemMessage",
}


def _message_text(entry: PublicMessageEntry) -> str:
    parts: list[str] = []
    for block in entry.content:
        if isinstance(block, TextContentBlock):
            parts.append(block.text)
        elif isinstance(block, ImageContentBlock):
            parts.append("[Image]")
    return "\n\n".join(parts)


def _effect_lines(entry: PublicEffectEntry) -> list[str]:
    lines = [f"ToolCall: {entry.title}"]
    match entry.state:
        case CompletedEffectState(output_text=output):
            lines.append(f"<OK> {_clip(output)}")
        case FailedEffectState(output_text=output, error=error):
            lines.append(f"<ERROR> {_clip(output or error.message)}")
        case CancelledEffectState(reason=reason) | SkippedEffectState(reason=reason):
            lines.append(f"<{entry.state.status.upper()}> {reason}")
        case _:
            pass
    return lines


def _clip(text: str) -> str:
    return fit_transcript(text.strip(), _TOOL_RESULT_CHARS)
