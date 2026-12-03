from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import re
from typing import Literal

from vibe.app_server._untyped_prompts import NOT_TYPED_BY_USER
from vibe.app_server.models import (
    DiscardedGenerationOutcome,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
)
from vibe.core.config import ModelConfig, UtilityFeature, VibeConfigSchema
from vibe.core.llm.utility_completion import (
    FAST_MODEL_CANDIDATES,
    ensure_utility_models_probed,
    run_utility_completion,
    select_utility_model,
)
from vibe.core.llm.utility_credentials import UtilityCredentials
from vibe.core.telemetry.send import TelemetryClient
from vibe.core.telemetry.types import LaunchContext
from vibe.observability.logging import logger

# Predict, don't advise: a suggestion nobody wanted costs a shown-and-ignored
# ghost text, so silence is the expected answer whenever the next step is not
# already implied by what the user asked.
SYSTEM_PROMPT = (
    "You predict the next message a user will type to a coding agent. You get the "
    "user's own messages from this session and the agent's last reply.\n\n"
    "Write the message the user is most likely to send next, in their own words, "
    'as they would type it. The test: would they think "I was about to type that"? '
    "Predict what they will do, not what you think they should do.\n\n"
    "Good predictions are short, concrete next steps grounded in what the user "
    "already asked for: the part of their request that is still left, trying or "
    "running what was just built, committing once the work is done, the option the "
    'user would pick when the agent offered choices, "yes" / "go ahead" when the '
    "agent asked whether to continue, or the short confirmation the agent asked "
    'for (such as "done") when it asked the user to do something themselves and '
    "report back.\n\n"
    "Reply with exactly NONE when the next step is not obvious from what the user "
    "said, when the agent's last reply reports an error, a failure or a "
    "misunderstanding it does not ask the user to fix, or when the message would "
    "touch credentials, secrets, "
    "private data or anything sensitive. NONE is often the right answer.\n\n"
    "Never write a question, thanks or praise, an idea the user did not raise, a "
    "step the agent asked the user to do themselves, or "
    'text in the agent\'s voice ("Let me", "I\'ll", "Here is").\n\n'
    "One line of 1 to 12 words, in the user's language and tone. Reply with only "
    "the message or NONE: no quotes, no markdown, no explanation."
)

MAX_USER_MESSAGES = 8
MAX_USER_MESSAGE_CHARS = 1000
MAX_REPLY_CHARS = 3000
MAX_SUGGESTION_WORDS = 12
MAX_SUGGESTION_CHARS = 160
TOTAL_TIMEOUT_SECONDS = 10.0
MAX_TOKENS = 60
# A model that cannot turn reasoning off spends output tokens on it first.
MAX_TOKENS_WITH_REASONING = 1024
# A sampled second answer has to agree with the greedy one: an unsure model's
# answers drift apart, and an unsure suggestion is one the user ignores.
# Offline this lifted matches per shown suggestion from 20% to 35%.
SECOND_ANSWER_TEMPERATURE = 0.7
MIN_WORD_OVERLAP = 0.5

# The model sometimes says "none" in the user's language instead of NONE, for
# instance echoing a user who asked the agent to answer "没有" when nothing applies.
_NO_SUGGESTION = frozenset({
    "none",
    "null",
    "nothing",
    "n/a",
    "(none)",
    "no suggestion",
    "没有",
    "沒有",
    "无",
    "無",
    "なし",
    "없음",
    "aucun",
    "aucune",
    "rien",
    "nada",
    "ninguno",
    "ninguna",
    "keine",
    "nichts",
})
_QUOTE_PAIRS = {'"': '"', "'": "'", "`": "`", "“": "”", "‘": "’"}
_AGENT_VOICE = re.compile(
    r"^(let me|let's see|i'll|i will|i can|i'm going|i am going|here is|here's)\b",
    re.IGNORECASE,
)
_PRAISE = re.compile(
    r"^(thanks?|thank you|thx|looks good|lgtm|great|perfect|nice|awesome|cool)"
    r"(\s+(job|work))?[\s!.]*$",
    re.IGNORECASE,
)
_WORD = re.compile(r"\w+")
# Kana and CJK ideographs are written without spaces, so one answer can sit
# inside the other's run of characters ("提交" in "提交吧"); other letters bound a
# word, so a short "ok" does not match inside "token".
_INSIDE_WORD = r"[^\W\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]"
_SECOND_SENTENCE = re.compile(r"[.!?]\s+\S|[。！？]\s*\S")


@dataclass(frozen=True, slots=True)
class SuggestionInput:
    user_messages: tuple[str, ...]
    last_reply: str


@dataclass(frozen=True, slots=True)
class PromptSuggestionContext:
    config: VibeConfigSchema
    session_id: str
    launch_context: LaunchContext | None
    telemetry: TelemetryClient | None
    credentials: UtilityCredentials | None
    http_transport_pool: object | None = None


class PromptSuggester:
    def __init__(self, context_getter: Callable[[], PromptSuggestionContext]) -> None:
        self._context_getter = context_getter

    async def suggest(
        self, entries: Sequence[PublicHistoryEntry], *, from_session_start: bool
    ) -> str | None:
        suggestion_input = build_suggestion_input(
            entries, from_session_start=from_session_start
        )
        if suggestion_input is None:
            return None
        try:
            async with asyncio.timeout(TOTAL_TIMEOUT_SECONDS):
                first, second = await self._answers(suggestion_input)
        except TimeoutError:
            logger.warning("Prompt suggestion timed out")
            return None
        except Exception:
            logger.warning("Prompt suggestion failed", exc_info=True)
            return None
        suggestion = clean_suggestion(first)
        if suggestion is None or not answers_agree(
            suggestion, clean_suggestion(second)
        ):
            return None
        return suggestion

    async def _answers(
        self, suggestion_input: SuggestionInput
    ) -> tuple[str | None, str | None]:
        context = self._context_getter()
        # Session open probes only the features on at open, and this one is
        # decided by the client, so without it a deployment off the public API
        # would run every suggestion on the session's own model.
        await ensure_utility_models_probed(
            context.config,
            features=(UtilityFeature.PROMPT_SUGGESTION,),
            credentials=context.credentials,
            http_transport_pool=context.http_transport_pool,
            launch_context=context.launch_context,
        )
        model, provider = select_utility_model(
            context.config,
            feature=UtilityFeature.PROMPT_SUGGESTION,
            credentials=context.credentials,
        )
        # Unlike a title, this runs after every turn: falling back to the
        # session's own model would double each turn's cost.
        if not _chosen_or_fast(context.config, model):
            return None, None
        thinking_off = "off" in model.thinking_levels

        async def answer(temperature: float | None) -> str | None:
            return await run_utility_completion(
                config=context.config,
                system_prompt=SYSTEM_PROMPT,
                user_content=suggestion_request(suggestion_input),
                max_tokens=MAX_TOKENS if thinking_off else MAX_TOKENS_WITH_REASONING,
                request_timeout_seconds=TOTAL_TIMEOUT_SECONDS,
                retry_budget_seconds=0,
                feature=UtilityFeature.PROMPT_SUGGESTION,
                skip_if_no_key=True,
                launch_context=context.launch_context,
                session_id=context.session_id,
                telemetry=context.telemetry,
                credentials=context.credentials,
                fixed_model=(model, provider),
                thinking="off" if thinking_off else None,
                temperature=temperature,
                http_transport_pool=context.http_transport_pool,
            )

        return await asyncio.gather(answer(None), answer(SECOND_ANSWER_TEMPERATURE))


def build_suggestion_input(
    entries: Sequence[PublicHistoryEntry], *, from_session_start: bool
) -> SuggestionInput | None:
    messages = [message for entry in entries if (message := _visible_message(entry))]
    # The latest turn left no answer: a suggestion from the reply before it
    # would follow up on work the user has moved past.
    if not messages or messages[-1][0] != "assistant":
        return None
    user_messages = [text for role, text in messages if role == "user"]
    if not user_messages:
        return None
    # The first message usually states the whole task; the latest ones say
    # where it stands. A page that starts mid-session has no first message to
    # pin, only an arbitrary older one.
    if len(user_messages) > MAX_USER_MESSAGES:
        latest = user_messages[-MAX_USER_MESSAGES:]
        user_messages = (
            [user_messages[0], *latest[1:]] if from_session_start else latest
        )
    return SuggestionInput(
        user_messages=tuple(text[:MAX_USER_MESSAGE_CHARS] for text in user_messages),
        last_reply=messages[-1][1][-MAX_REPLY_CHARS:],
    )


def suggestion_request(suggestion_input: SuggestionInput) -> str:
    user_messages = "\n".join(
        f"<message>\n{text}\n</message>" for text in suggestion_input.user_messages
    )
    return (
        f"<user_messages>\n{user_messages}\n</user_messages>\n\n"
        f"<agent_last_reply>\n{suggestion_input.last_reply}\n</agent_last_reply>\n\n"
        "Predict the user's next message, or reply NONE."
    )


def clean_suggestion(content: str | None) -> str | None:
    if not content:
        return None
    text = _unwrap_quotes(content.strip())
    if not text or _unwanted(text):
        return None
    return text


def answers_agree(first: str, second: str | None) -> bool:
    if second is None:
        return False
    first, second = first.casefold(), second.casefold()
    if _contains_words(first, second) or _contains_words(second, first):
        return True
    first_words = set(_WORD.findall(first))
    second_words = set(_WORD.findall(second))
    all_words = first_words | second_words
    if not all_words:
        return False
    return len(first_words & second_words) / len(all_words) >= MIN_WORD_OVERLAP


def _contains_words(text: str, part: str) -> bool:
    pattern = rf"(?<!{_INSIDE_WORD}){re.escape(part)}(?!{_INSIDE_WORD})"
    return re.search(pattern, text) is not None


def _unwanted(text: str) -> bool:
    return (
        text.rstrip(".。").casefold() in _NO_SUGGESTION
        or "\n" in text
        or len(text) > MAX_SUGGESTION_CHARS
        or len(text.split()) > MAX_SUGGESTION_WORDS
        or text.endswith(("?", "？"))
        or _SECOND_SENTENCE.search(text) is not None
        or text.startswith(("# ", "- ", "* ", "```"))
        or _AGENT_VOICE.match(text) is not None
        or _PRAISE.match(text) is not None
    )


def _chosen_or_fast(config: VibeConfigSchema, model: ModelConfig) -> bool:
    if config.get_utility_model(UtilityFeature.PROMPT_SUGGESTION):
        return True
    return any(model.name == candidate.name for candidate in FAST_MODEL_CANDIDATES)


def _visible_message(
    entry: PublicHistoryEntry,
) -> tuple[Literal["user", "assistant"], str] | None:
    if not isinstance(entry, PublicMessageEntry):
        return None
    if entry.generation_status is not PublicEntryGenerationStatus.COMPLETED:
        return None
    if isinstance(entry.outcome, DiscardedGenerationOutcome):
        return None
    if entry.role == "system" or _not_typed_by_user(entry):
        return None
    text = entry.text.strip()
    if not text:
        return None
    return entry.role, text


def _not_typed_by_user(entry: PublicMessageEntry) -> bool:
    display = entry.user_display_content
    return display is not None and any(
        block.get("type") in NOT_TYPED_BY_USER for block in display.content
    )


def _unwrap_quotes(text: str) -> str:
    # Only a pair that wraps the whole text: "Run `pnpm test`" or "`a` and `b`"
    # keep their quotes.
    closing = _QUOTE_PAIRS.get(text[:1])
    if closing is None or not text.endswith(closing):
        return text
    inner = text[1:-1]
    if text[0] in inner or closing in inner:
        return text
    return inner.strip()
