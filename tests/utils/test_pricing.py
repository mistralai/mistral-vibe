"""Session pricing bills cached tokens without a cache rate at the input rate;
a model with no non-zero rate is unpriced.
"""

from __future__ import annotations

import pytest

from vibe.utils.pricing import has_configured_price, session_token_cost


def _cost(
    *,
    prompt: int = 1_000_000,
    completion: int = 1_000_000,
    cached: int = 0,
    input_price: float = 2.0,
    output_price: float = 6.0,
    cached_price: float | None = None,
) -> float:
    return session_token_cost(
        prompt_tokens=prompt,
        completion_tokens=completion,
        cached_tokens=cached,
        input_price_per_million=input_price,
        output_price_per_million=output_price,
        cached_input_price_per_million=cached_price,
    )


@pytest.mark.parametrize(
    ("input_price", "output_price", "cached_price", "priced"),
    [
        (0.0, 0.0, None, False),
        (0.0, 0.0, 0.0, False),
        (2.0, 0.0, None, True),
        (0.0, 6.0, None, True),
        (0.0, 0.0, 0.2, True),
    ],
)
def test_any_non_zero_rate_makes_a_model_priced(
    input_price: float, output_price: float, cached_price: float | None, priced: bool
) -> None:
    assert (
        has_configured_price(
            input_price_per_million=input_price,
            output_price_per_million=output_price,
            cached_input_price_per_million=cached_price,
        )
        is priced
    )


def test_cached_tokens_with_a_cache_rate_are_billed_at_it() -> None:
    assert _cost(cached=400_000, cached_price=0.2) == pytest.approx(
        0.6 * 2.0 + 0.4 * 0.2 + 6.0
    )


def test_cached_tokens_without_a_cache_rate_are_billed_at_the_input_rate() -> None:
    assert _cost(cached=400_000) == pytest.approx(2.0 + 6.0)


def test_cached_beyond_prompt_is_clamped() -> None:
    assert _cost(prompt=100, completion=0, cached=1_000, cached_price=0.0) == 0.0
