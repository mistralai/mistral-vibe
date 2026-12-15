"""What a goal spent, per model, priced at the rates configured when it was spent.

The adapter feeds the session's token usage (root and subagents) to a
``GoalSpendMeter``, which books each new delta at the rates of the model that
session uses then. A turn's spend is the meter's total now minus its total when
the turn started, the same way a turn's tokens are counted, so a model switch
mid-goal keeps the earlier usage at the earlier model's rates.

Spend is priced like ``/status`` and the spend cap (``session_token_cost``):
cached prompt tokens without a cached input rate are billed at the input rate.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from vibe.app_server.models import GoalCost, GoalModelCost, TokenUsage
from vibe.utils.pricing import has_configured_price, session_token_cost

if TYPE_CHECKING:
    from vibe.core.config.models import ModelConfig

__all__ = ["GoalSpend", "GoalSpendMeter", "ModelRates", "ModelSpend"]


@dataclass(frozen=True, slots=True)
class ModelRates:
    """A model's label and configured rates, in dollars per million tokens.

    ``alias`` keys its spend: display names need not be unique, and two
    models sharing one must not merge their spend.
    """

    model: str
    input_price: float = 0.0
    output_price: float = 0.0
    cached_input_price: float | None = None
    alias: str = ""

    @classmethod
    def of(cls, model: ModelConfig) -> ModelRates:
        return cls(
            model=model.display_name or model.alias,
            input_price=model.input_price,
            output_price=model.output_price,
            cached_input_price=model.cached_input_price,
            alias=model.alias,
        )

    @property
    def key(self) -> str:
        """The key of its spend in ``GoalSpend.models``."""
        return self.alias or self.model

    @property
    def priced(self) -> bool:
        """Whether usage is priced, and so whether a cost budget can apply.

        ``goal/set`` and ``ModelConfigView.cost_budget_available`` both read it.
        """
        return has_configured_price(
            input_price_per_million=self.input_price,
            output_price_per_million=self.output_price,
            cached_input_price_per_million=self.cached_input_price,
        )


class ModelSpend(BaseModel):
    """What one model spent. Counts, not flags, so spends subtract exactly."""

    model_config = ConfigDict(extra="ignore")

    # The label clients show; empty means the spend's key.
    model: str = ""
    amount_usd: float = 0.0
    # Prompt and completion tokens booked at configured rates.
    priced_tokens: int = 0
    # Prompt and completion tokens of usage with no configured rates.
    unpriced_tokens: int = 0

    def combined(
        self, other: ModelSpend, op: Callable[[float, float], float]
    ) -> ModelSpend:
        """Each count combined with ``other``'s by ``op``, never below zero."""
        return ModelSpend(
            model=other.model or self.model,
            amount_usd=max(0.0, op(self.amount_usd, other.amount_usd)),
            priced_tokens=max(0, int(op(self.priced_tokens, other.priced_tokens))),
            unpriced_tokens=max(
                0, int(op(self.unpriced_tokens, other.unpriced_tokens))
            ),
        )

    @property
    def empty(self) -> bool:
        # Tokens, not the amount: a subtraction may leave a float residue.
        return not (self.priced_tokens or self.unpriced_tokens)


class GoalSpend(BaseModel):
    """What a goal, a turn or a session spent, by model alias, in first-used order."""

    model_config = ConfigDict(extra="ignore")

    models: dict[str, ModelSpend] = Field(default_factory=dict)

    def plus(self, other: GoalSpend) -> GoalSpend:
        return self._merged(other, lambda a, b: a + b)

    def minus(self, other: GoalSpend) -> GoalSpend:
        """What this spent beyond ``other``; never below zero."""
        return self._merged(other, lambda a, b: a - b)

    def at_least(self, other: GoalSpend) -> GoalSpend:
        """Each count the larger of the two: a running turn's count never drops."""
        return self._merged(other, max)

    def _merged(
        self, other: GoalSpend, op: Callable[[float, float], float]
    ) -> GoalSpend:
        if not other.models:
            return self
        zero = ModelSpend()
        models: dict[str, ModelSpend] = {}
        for key in {**self.models, **other.models}:
            mine = self.models.get(key, zero)
            merged = mine.combined(other.models.get(key, zero), op)
            if not merged.empty:
                models[key] = merged
        return GoalSpend(models=models)

    def cost(self, *, cost_budgeted: bool = False) -> GoalCost | None:
        """The public cost, or None until a model with configured rates was used.

        Under a cost budget, usage of unpriced models alone is a partial $0
        cost, so clients say that the budget does not count it.
        """
        priced = any(spend.priced_tokens for spend in self.models.values())
        if not priced and not (cost_budgeted and self.models):
            return None
        labels = Counter(spend.model or key for key, spend in self.models.items())
        return GoalCost(
            amount_usd=sum(spend.amount_usd for spend in self.models.values()),
            is_partial=any(spend.unpriced_tokens for spend in self.models.values()),
            models=[
                GoalModelCost(
                    model=_label(key, spend.model, labels),
                    amount_usd=spend.amount_usd if spend.priced_tokens else None,
                )
                for key, spend in self.models.items()
            ],
        )


def _label(key: str, model: str, labels: Counter[str]) -> str:
    """The model's display name, followed by its alias when another model shares it."""
    label = model or key
    return f"{label} ({key})" if labels[label] > 1 and label != key else label


def _spend_of(
    rates: ModelRates, *, prompt_tokens: int, completion_tokens: int, cached_tokens: int
) -> GoalSpend:
    tokens = prompt_tokens + completion_tokens
    spend = (
        ModelSpend(
            model=rates.model,
            amount_usd=session_token_cost(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cached_tokens=cached_tokens,
                input_price_per_million=rates.input_price,
                output_price_per_million=rates.output_price,
                cached_input_price_per_million=rates.cached_input_price,
            ),
            priced_tokens=tokens,
        )
        if rates.priced
        else ModelSpend(model=rates.model, unpriced_tokens=tokens)
    )
    return GoalSpend(models={rates.key: spend})


class GoalSpendMeter:
    """A session's cumulative spend, root and subagents, booked as it grows.

    Each session's usage is cumulative; the meter books what it gained since
    last seen at the rates ``rates`` gives for that session now. A usage that
    goes down (a reset) books nothing, and only usage beyond its highest seen
    point is booked later, so nothing is booked twice.
    """

    def __init__(self) -> None:
        self._seen: dict[str, TokenUsage] = {}
        self.total = GoalSpend()

    def observe(
        self,
        usages: Iterable[tuple[str, TokenUsage | None]],
        rates: Callable[[str], ModelRates],
    ) -> GoalSpend:
        """Book each ``(session_id, usage)``'s growth; the total after."""
        for session_id, usage in usages:
            if usage is None:
                continue
            seen = self._seen.get(session_id, TokenUsage())
            prompt = max(0, usage.input_tokens - seen.input_tokens)
            completion = max(0, usage.output_tokens - seen.output_tokens)
            cached = max(0, usage.cached_input_tokens - seen.cached_input_tokens)
            self._seen[session_id] = TokenUsage(
                input_tokens=max(seen.input_tokens, usage.input_tokens),
                output_tokens=max(seen.output_tokens, usage.output_tokens),
                cached_input_tokens=max(
                    seen.cached_input_tokens, usage.cached_input_tokens
                ),
            )
            if not (prompt or completion):
                continue
            self.total = self.total.plus(
                _spend_of(
                    rates(session_id),
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                    cached_tokens=cached,
                )
            )
        return self.total
