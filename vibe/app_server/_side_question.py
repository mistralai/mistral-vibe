"""`/btw`: answer a side question from the transcript, without tools or history."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
import time

from vibe.app_server._conversation_summary import summary_details
from vibe.app_server._utility_call_context import UtilityCallContext
from vibe.app_server.models import (
    DiscardedGenerationOutcome,
    FailedEffectState,
    PendingEffectState,
    PublicAgentResultEntry,
    PublicCheckpointEntry,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    SkippedEffectState,
)
from vibe.core.llm.reasoning import lowest_first
from vibe.core.llm.utility_completion import run_utility_completion

SYSTEM_PROMPT = (
    "You answer a quick side question about a session between a user and a coding "
    "agent. You get the session's transcript so far: messages, tool calls with "
    "their (shortened) output, and subagent results. The agent may still be "
    "working, so its last message or tool call can be unfinished, and long "
    "sessions leave out older messages.\n\n"
    "You cannot run tools, read files or take any action. Answer from the "
    "transcript and your general knowledge only, and say plainly when the "
    "transcript does not hold the answer.\n\n"
    "Earlier side questions and your answers to them, if any, come before the "
    "new one, which may follow up on them.\n\n"
    "Your answers show in a small panel and never join the session: the agent "
    "will not see the questions or the answers, so do not address it.\n\n"
    "Be brief and direct: a few sentences or a short list. Markdown is fine. "
    "Reply in the language of the question."
)

MAX_TRANSCRIPT_CHARS = 60_000
MAX_MESSAGE_CHARS = 4_000
MAX_TOOL_OUTPUT_CHARS = 1_500
MAX_PREVIOUS = 10
MAX_TOKENS = 2_000
REQUEST_TIMEOUT_SECONDS = 90.0
RETRY_BUDGET_SECONDS = 10.0
# A streamed answer is told at most this often; the response carries the whole of it.
STREAM_INTERVAL_SECONDS = 0.05
OMITTED = "[… earlier messages left out …]"


class SideQuestionError(Exception):
    """The answer could not be written; the message says why."""


class SideQuestionAnswerer:
    def __init__(self, context_getter: Callable[[], UtilityCallContext]) -> None:
        self._context_getter = context_getter

    async def answer(
        self,
        entries: Sequence[PublicHistoryEntry],
        question: str,
        *,
        previous: Sequence[tuple[str, str]] = (),
        from_session_start: bool,
        on_text: Callable[[str], Awaitable[None]] | None = None,
    ) -> str | None:
        context = self._context_getter()
        model = context.config.get_active_model()
        provider = context.config.get_provider_for_model(model)
        # The lowest level: a quick answer, and no reasoning eating the cap.
        levels = lowest_first(model.thinking_levels)
        thinking = levels[0] if levels else None
        from vibe.core.llm.completion import UtilityCompletionError

        throttle = None if on_text is None else _Throttle(on_text)
        try:
            text = await run_utility_completion(
                config=context.config,
                system_prompt=SYSTEM_PROMPT,
                user_content=side_question_request(
                    entries,
                    question,
                    previous=previous,
                    from_session_start=from_session_start,
                ),
                max_tokens=MAX_TOKENS,
                request_timeout_seconds=REQUEST_TIMEOUT_SECONDS,
                retry_budget_seconds=RETRY_BUDGET_SECONDS,
                call_type="secondary_call",
                launch_context=context.launch_context,
                session_id=context.session_id,
                telemetry=context.telemetry,
                credentials=context.credentials,
                fixed_model=(model, provider),
                # Sample as the session does: greedy sends top_p 1, which Claude refuses.
                use_model_temperature=True,
                thinking=thinking,
                http_transport_pool=context.http_transport_pool,
                on_text=None if throttle is None else throttle.tell,
                completion_backend=context.completion_backend,
            )
        except UtilityCompletionError as exc:
            # The provider's own one-line explanation, never its raw failure.
            raise SideQuestionError(
                exc.explanation or "the model call failed."
            ) from exc
        finally:
            if throttle is not None:
                throttle.close()
        return (text or "").strip() or None


class _Throttle:
    """Tells ``on_text`` at most every ``STREAM_INTERVAL_SECONDS``, the latest text last."""

    def __init__(self, on_text: Callable[[str], Awaitable[None]]) -> None:
        self._on_text = on_text
        self._last = float("-inf")
        self._pending: str | None = None
        self._timer: asyncio.Task[None] | None = None

    async def tell(self, text: str) -> None:
        self._pending = text
        wait = self._last + STREAM_INTERVAL_SECONDS - time.monotonic()
        if wait <= 0:
            await self._send()
        elif self._timer is None:
            self._timer = asyncio.create_task(self._send_after(wait))

    async def _send_after(self, wait: float) -> None:
        await asyncio.sleep(wait)
        self._timer = None
        await self._send()

    async def _send(self) -> None:
        text, self._pending = self._pending, None
        if text is None:
            return
        self._last = time.monotonic()
        await self._on_text(text)

    def close(self) -> None:
        # The response carries the whole answer, so a pending text is not sent.
        if self._timer is not None:
            self._timer.cancel()


def side_question_request(
    entries: Sequence[PublicHistoryEntry],
    question: str,
    *,
    previous: Sequence[tuple[str, str]] = (),
    from_session_start: bool,
) -> str:
    rendered = [(entry, block) for entry in entries if (block := _block(entry))]
    blocks = [block for _, block in rendered]
    task = next((i for i, (entry, _) in enumerate(rendered) if _is_user(entry)), None)
    # The latest summary only: each block is shortened, so the pinned text stays far under the cap.
    summary = next(
        (
            i
            for i in reversed(range(len(rendered)))
            if isinstance(rendered[i][0], PublicCheckpointEntry)
        ),
        None,
    )
    first = task if from_session_start else None
    pinned = sorted({i for i in (summary, first) if i is not None})
    transcript = "\n\n".join(
        _fit(blocks, pinned=pinned, from_session_start=from_session_start)
    )
    earlier = "".join(
        f"<question>\n{_shorten(asked.strip(), MAX_MESSAGE_CHARS)}\n</question>\n"
        f"<answer>\n{_shorten(answer.strip(), MAX_MESSAGE_CHARS)}\n</answer>\n"
        for asked, answer in previous[-MAX_PREVIOUS:]
    )
    thread = f"<earlier_side_questions>\n{earlier}</earlier_side_questions>\n\n"
    return (
        f"<transcript>\n{transcript}\n</transcript>\n\n"
        f"{thread if earlier else ''}"
        f"<side_question>\n{_shorten(question.strip(), MAX_MESSAGE_CHARS)}\n</side_question>"
    )


def _block(entry: PublicHistoryEntry) -> str | None:
    match entry:
        case PublicEffectEntry():
            return _tool_block(entry)
        case PublicAgentResultEntry():
            body = _shorten(entry.output or entry.message or "", MAX_TOOL_OUTPUT_CHARS)
            return f'<subagent path="{entry.agent_path}" outcome="{entry.outcome}">\n{body}\n</subagent>'
        case PublicMessageEntry() if entry.role != "system":
            return _message_block(entry)
        case PublicCheckpointEntry(kind="summary"):
            details = summary_details(entry)
            body = (
                None
                if details is None
                else _shorten(details.summary.strip(), MAX_MESSAGE_CHARS)
            )
            return (
                f"<summary_of_earlier_messages>\n{body}\n</summary_of_earlier_messages>"
                if body
                else None
            )
        case _:
            return None


def _is_user(entry: PublicHistoryEntry) -> bool:
    return isinstance(entry, PublicMessageEntry) and entry.role == "user"


def _message_block(entry: PublicMessageEntry) -> str | None:
    if isinstance(entry.outcome, DiscardedGenerationOutcome):
        return None
    text = _shorten(entry.text.strip(), MAX_MESSAGE_CHARS)
    if not text:
        return None
    unfinished = entry.generation_status is PublicEntryGenerationStatus.IN_PROGRESS
    status = ' status="still writing"' if unfinished else ""
    return f"<{entry.role}{status}>\n{text}\n</{entry.role}>"


def _tool_block(entry: PublicEffectEntry) -> str:
    state = entry.state
    match state:
        case FailedEffectState():
            output = f"{state.error.message}\n{state.output_text}"
        case PendingEffectState() | SkippedEffectState():
            output = ""
        case _:
            output = state.output_text
    head = f'<tool title="{entry.title}" status="{state.status}">'
    body = _shorten(output.strip(), MAX_TOOL_OUTPUT_CHARS)
    return f"{head}\n{body}\n</tool>" if body else f"{head}</tool>"


def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[: limit // 2]}\n[…]\n{text[-limit // 2 :]}"


def _fit(
    blocks: list[str], *, pinned: list[int], from_session_start: bool
) -> list[str]:
    """Keep the pinned blocks, the task and summaries of earlier messages, then the latest blocks."""
    if (
        from_session_start
        and sum(len(block) for block in blocks) <= MAX_TRANSCRIPT_CHARS
    ):
        return blocks
    budget = MAX_TRANSCRIPT_CHARS - sum(len(blocks[i]) for i in pinned)
    kept = set(pinned)
    for index in reversed(range(len(blocks))):
        if index in kept:
            continue
        if len(blocks[index]) > budget:
            break
        kept.add(index)
        budget -= len(blocks[index])
    fitted: list[str] = [] if from_session_start else [OMITTED]
    for index, block in enumerate(blocks):
        if index in kept:
            fitted.append(block)
        elif fitted and fitted[-1] != OMITTED:
            fitted.append(OMITTED)
    return fitted
