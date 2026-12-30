"""Context windows learned from a provider's refusals, for one process.

A server can advertise a larger ``max_context_length`` than it serves: a MAIS
install reads it from the model's recipe, so ``ministral-3b`` advertises 131,072
tokens and serves 16,384. Vibe sizes its prompts, and where it compacts, from
the advertised window, so every request past the real one is refused.

When the provider refuses a request as too long, the window it serves is
learned and kept per server, model and credential, and every later derivation
of a session on them compiles its routes to it:

- A refusal that states the limit (Mistral's "64000 maximum context length",
  OpenAI's "maximum context length is 262144") gives it exactly.
- A refusal that does not (a MAIS server's "The prompt exceeds the model's
  context limit") steps the window down, but only when Core counted the
  refused request well under the window and it held no image: then the
  window, not Core's token estimate, is most likely wrong. A refusal of a
  request near the window is Core's to absorb, by correcting its estimate and
  compacting, so a server that serves what it advertises never has its window
  lowered by text Core counts about right. Text Core undercounts by a third or
  more (dense CJK) can still step a correct window down on such a server; the
  window stays above about half the real one, and a restart forgets it.

The window is learned for the model the refused request was for: the agent's,
or the compaction model's for a refused summary. A learned window only ever
lowers the window a session runs on. The session that was refused runs on it
from its next turn and every session derived after it from its start; another
session already open keeps its window until it is refused in turn. It lives as
long as the process: a restart learns it again from one refusal.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import re
import threading

from mistralai_vibe_local_harness.vibe.completion_profile import MINIMUM_CONTEXT_WINDOW

# The window a step-down learns, as a share of the refused request's size: the
# real window is below that size, by an unknown margin.
STEP_DOWN_SHARE = 0.9
# A refused request Core counted under this share of the window says the
# window is wrong: Core's estimate is not off by that much for text.
_REFUSED_UNDER_WINDOW_SHARE = 0.75
# A stated limit below this is not a context window.
_SMALLEST_STATED_LIMIT = 1_024

_NUMBER = r"(\d[\d,_]*)"
# The wordings that state a model's context window, in the order tried.
_STATED_LIMIT_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # Mistral and Harmattan: "... with 64000 maximum context length",
        # "Prompt 20000 > 16384 maximum context length".
        rf"{_NUMBER}\s+maximum context length",
        # OpenAI and vLLM: "This model's maximum context length is 262144 tokens".
        rf"maximum context length is\s+{_NUMBER}",
        # vLLM: "longer than the maximum model length of 32768".
        rf"maximum model length of\s+{_NUMBER}",
        # Anthropic: "prompt is too long: 208000 tokens > 200000 maximum".
        rf">\s*{_NUMBER}\s+maximum",
    )
)


@dataclass(frozen=True, slots=True)
class ContextLimitKey:
    """Where a learned window holds: a server, a model on it, and a credential."""

    endpoint: str
    model: str
    credential: str


@dataclass(frozen=True, slots=True)
class LearnedContextLimit:
    tokens: int
    # Stated by the provider, rather than stepped down to.
    exact: bool


class ContextLimits:
    """The windows this process learned. Read from derivations' worker threads."""

    def __init__(self) -> None:
        self._limits: dict[ContextLimitKey, LearnedContextLimit] = {}
        self._lock = threading.Lock()

    def get(self, key: ContextLimitKey) -> int | None:
        with self._lock:
            learned = self._limits.get(key)
        return None if learned is None else learned.tokens

    def learn(
        self, key: ContextLimitKey, tokens: int, *, exact: bool, window: int
    ) -> bool:
        """Keep ``tokens`` as the window of ``key``; answers whether it changed.

        Only a window below ``window``, the one the session runs on, is kept. A
        stated limit replaces a stepped-down one; a step-down only lowers a
        window that was not stated.
        """
        if tokens >= window:
            return False
        with self._lock:
            current = self._limits.get(key)
            if current is not None:
                if current.exact and (not exact or tokens == current.tokens):
                    return False
                if not exact and tokens >= current.tokens:
                    return False
            self._limits[key] = LearnedContextLimit(tokens, exact)
            return True

    def learned(self) -> dict[ContextLimitKey, int]:
        """Every window learned so far."""
        with self._lock:
            return {key: learned.tokens for key, learned in self._limits.items()}

    def clear(self) -> None:
        with self._lock:
            self._limits.clear()


PROCESS_CONTEXT_LIMITS = ContextLimits()


def effective_context_window(advertised: int | None, learned: int | None) -> int | None:
    """The window a route runs on: the advertised one, lowered to what was learned.

    A learned window below the smallest a profile takes is raised to it: the
    model cannot hold Vibe's prompt either way, and a session that compiles
    can still tell the user so.
    """
    if learned is None:
        return advertised
    learned = max(learned, MINIMUM_CONTEXT_WINDOW)
    return learned if advertised is None else min(advertised, learned)


def stated_context_limit(text: str) -> int | None:
    """The context window a provider's refusal states, or ``None``."""
    for pattern in _STATED_LIMIT_PATTERNS:
        match = pattern.search(text)
        if match is None:
            continue
        tokens = int(re.sub(r"[,_]", "", match.group(1)))
        if tokens >= _SMALLEST_STATED_LIMIT:
            return tokens
    return None


@dataclass(frozen=True, slots=True)
class Refusal:
    """Core's count of a request the provider refused as too long."""

    refused_estimate: int
    # The window of the model the request was for.
    context_window: int

    @classmethod
    def read(cls, details: object) -> Refusal | None:
        """Read Core's ``request_too_long`` details; ``None`` when incomplete."""
        if not isinstance(details, Mapping):
            return None
        estimate = _count(details.get("refused_estimate"))
        window = _count(details.get("context_window"))
        if estimate is None or window is None:
            return None
        return cls(estimate, window)

    def step_down(self) -> int | None:
        """The window to learn when the provider stated none, or ``None``.

        A step below the refused request's size, when Core counted it well
        under the window; a request near the window is an estimate Core
        corrects on its own.
        """
        if self.refused_estimate >= self.context_window * _REFUSED_UNDER_WINDOW_SHARE:
            return None
        return math.floor(self.refused_estimate * STEP_DOWN_SHARE)


def too_small_message(model: str) -> str:
    # No number: a window stepped down to is only below the refused request.
    return (
        f"`{model}` on this server serves too little context for Vibe's"
        " instructions and tools. Switch to a model with a larger context window."
    )


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value
