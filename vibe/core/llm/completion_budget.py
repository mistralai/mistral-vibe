"""A run's completion token and price limits, which every model call of its
Session tree is admitted by and charged to.

Vibe's own, for target Sessions, which take it without the local runtime
package. Local Sessions take the local runtime's ``SharedCompletionBudget``,
which counts the same way. ``_runtime.py`` builds the one the Session's
runtime takes.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import math
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import SharedCompletionBudget

BudgetStopReason = Literal["token_limit", "price_limit", "pricing_unavailable"]
"""Why a call is refused: a spent limit interrupts the Turn,
``pricing_unavailable`` (a price limit and a model with no price) fails it."""


class CompletionPrice(Protocol):
    """A model's USD prices per million tokens, as a model route carries them."""

    @property
    def input_per_million(self) -> float: ...
    @property
    def output_per_million(self) -> float: ...
    @property
    def cached_input_per_million(self) -> float | None: ...


@dataclass(frozen=True, slots=True)
class CompletionTokens:
    """The tokens one provider attempt used."""

    input_tokens: int
    output_tokens: int
    cached_input_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        # As the local runtime counts it: a provider's own total may add
        # tokens, such as reasoning, that its output count leaves out.
        return self.input_tokens + self.output_tokens


class CompletionSpendBudget:
    """The token and price limits of one root Session tree.

    A call is admitted once, before it starts, and its provider retries run to
    the end; calls admitted before a sibling spends the limit may finish and
    overshoot it.
    """

    def __init__(
        self, *, max_total_tokens: int | None = None, max_price: float | None = None
    ) -> None:
        if max_total_tokens is None and max_price is None:
            raise ValueError("a completion budget needs at least one limit")
        if max_total_tokens is not None and max_total_tokens < 0:
            raise ValueError("max_total_tokens must be nonnegative")
        if max_price is not None and (not math.isfinite(max_price) or max_price < 0):
            raise ValueError("max_price must be finite and nonnegative")
        self.max_total_tokens = max_total_tokens
        self.max_price = max_price
        self._total_tokens = 0
        self._price = 0.0
        self._reason: BudgetStopReason | None = None
        self._lock = asyncio.Lock()

    async def admission_reason(
        self, pricing: CompletionPrice | None
    ) -> BudgetStopReason | None:
        """Why another call is refused, or None to admit it."""
        async with self._lock:
            if self._reason is None:
                self._reason = self._limit_reason()
            if self._reason is None and self.max_price is not None and pricing is None:
                self._reason = "pricing_unavailable"
            return self._reason

    async def record(
        self, usage: CompletionTokens, pricing: CompletionPrice | None
    ) -> None:
        """Add one provider attempt's usage to the tree's totals."""
        async with self._lock:
            self._total_tokens += usage.total_tokens
            if self.max_price is not None:
                if pricing is None:
                    if self._reason is None:
                        self._reason = "pricing_unavailable"
                    return
                self._price += _cost(usage, pricing)
            if self._reason is None:
                self._reason = self._limit_reason()

    def _limit_reason(self) -> BudgetStopReason | None:
        if (
            self.max_total_tokens is not None
            and self._total_tokens >= self.max_total_tokens
        ):
            return "token_limit"
        if self.max_price is not None and self._price_reached(self.max_price):
            return "price_limit"
        return None

    def _price_reached(self, max_price: float) -> bool:
        if max_price == 0:
            # A zero ceiling admits calls until one costs anything.
            return self._price > 0
        return self._price >= max_price


type RunCompletionBudget = SharedCompletionBudget | CompletionSpendBudget
"""A run's budget: the local runtime's on local Sessions, Vibe's on target
Sessions."""


def _cost(usage: CompletionTokens, pricing: CompletionPrice) -> float:
    cached = min(usage.input_tokens, usage.cached_input_tokens)
    cached_price = (
        pricing.input_per_million
        if pricing.cached_input_per_million is None
        else pricing.cached_input_per_million
    )
    return (
        (usage.input_tokens - cached) * pricing.input_per_million
        + cached * cached_price
        + usage.output_tokens * pricing.output_per_million
    ) / 1_000_000


__all__ = [
    "BudgetStopReason",
    "CompletionPrice",
    "CompletionSpendBudget",
    "CompletionTokens",
    "RunCompletionBudget",
]
