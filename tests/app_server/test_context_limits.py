"""Context windows learned from a provider's refusals as too long."""

from __future__ import annotations

import pytest

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from mistralai_vibe_local_harness.vibe.completion_profile import MINIMUM_CONTEXT_WINDOW
from vibe.app_server._context_limits import (
    ContextLimitKey,
    ContextLimits,
    Refusal,
    effective_context_window,
    stated_context_limit,
)

_KEY = ContextLimitKey("https://mais.example/v1", "ministral-3b", "credential")


@pytest.mark.parametrize(
    ("text", "limit"),
    [
        pytest.param(
            "Prompt contains 64100 tokens and 0 draft tokens, too large for model"
            " with 64000 maximum context length",
            64_000,
            id="mistral",
        ),
        pytest.param(
            "Prompt 20000 > 16384 maximum context length", 16_384, id="harmattan"
        ),
        pytest.param(
            "This model's maximum context length is 262,144 tokens. However, you"
            " requested 300000 tokens",
            262_144,
            id="openai",
        ),
        pytest.param(
            "The encoder prompt (length 40000) is longer than the maximum model"
            " length of 32768.",
            32_768,
            id="vllm",
        ),
        pytest.param(
            "prompt is too long: 208000 tokens > 200000 maximum",
            200_000,
            id="anthropic",
        ),
        pytest.param(
            "The prompt exceeds the model's context limit. Reduce the prompt length.",
            None,
            id="mais-without-a-limit",
        ),
        pytest.param("Prompt 900 > 512 maximum context length", None, id="too-small"),
    ],
)
def test_the_limit_a_refusal_states_is_read(text: str, limit: int | None) -> None:
    """*Prepare*: A provider's refusal as too long.
    *Do*: Read the limit it states.
    *Assert*: The context window it names, or none when it names none.
    """
    # Do
    stated = stated_context_limit(text)

    # Assert
    assert stated == limit


def test_a_refusal_well_under_the_window_steps_it_down() -> None:
    """*Prepare*: Core's count of a request refused at 18,000 tokens of a
    131,072-token window.
    *Do*: Read it and take its step-down.
    *Assert*: The window steps down to 90% of the refused request.
    """
    # Prepare
    details = {
        "refused_estimate": 18_000,
        "estimate_correction": 131_072 / 18_000,
        "context_window": 131_072,
    }

    # Do
    refusal = Refusal.read(details)

    # Assert
    assert refusal is not None
    assert refusal.step_down() == 16_200


@pytest.mark.parametrize(
    "estimate",
    [
        pytest.param(98_304, id="three-quarters-of-the-window"),
        pytest.param(120_000, id="near-the-window"),
    ],
)
def test_a_refusal_near_the_window_keeps_it(estimate: int) -> None:
    """*Prepare*: Core's count of a request refused at 3/4 of the window or more,
    which an estimate a little short explains.
    *Do*: Take its step-down.
    *Assert*: There is none.
    """
    # Prepare
    refusal = Refusal.read({"refused_estimate": estimate, "context_window": 131_072})

    # Do
    assert refusal is not None
    step_down = refusal.step_down()

    # Assert
    assert step_down is None


def test_incomplete_details_are_no_refusal() -> None:
    """*Prepare*: Details without Core's count.
    *Do*: Read them.
    *Assert*: They are no refusal.
    """
    # Do
    refusal = Refusal.read({"context_window": 131_072})

    # Assert
    assert refusal is None


def test_a_learned_window_only_lowers_and_a_stated_one_wins() -> None:
    """*Prepare*: An empty store.
    *Do*: Learn a window above the running one, a step-down, a higher step-down,
    a stated limit, then a lower step-down.
    *Assert*: Only the first step-down and the stated limit are kept.
    """
    # Prepare
    limits = ContextLimits()

    # Do
    learned = [
        limits.learn(_KEY, 200_000, exact=False, window=131_072),
        limits.learn(_KEY, 20_000, exact=False, window=131_072),
        limits.learn(_KEY, 30_000, exact=False, window=131_072),
        limits.learn(_KEY, 16_384, exact=True, window=131_072),
        limits.learn(_KEY, 10_000, exact=False, window=16_384),
    ]

    # Assert
    assert learned == [False, True, False, True, False]
    assert limits.get(_KEY) == 16_384


def test_another_credential_learns_its_own_window() -> None:
    """*Prepare*: A window learned for one credential on a server.
    *Do*: Read the window of another credential there.
    *Assert*: It has none.
    """
    # Prepare
    limits = ContextLimits()
    limits.learn(_KEY, 16_384, exact=True, window=131_072)

    # Do
    other = limits.get(ContextLimitKey(_KEY.endpoint, _KEY.model, "another"))

    # Assert
    assert other is None


@pytest.mark.parametrize(
    ("advertised", "learned", "effective"),
    [
        pytest.param(131_072, None, 131_072, id="nothing-learned"),
        pytest.param(131_072, 16_384, 16_384, id="lowered"),
        pytest.param(None, 16_384, 16_384, id="nothing-advertised"),
        pytest.param(131_072, 8_000, MINIMUM_CONTEXT_WINDOW, id="below-the-minimum"),
    ],
)
def test_the_effective_window(
    advertised: int | None, learned: int | None, effective: int | None
) -> None:
    """*Prepare*: An advertised window and what was learned.
    *Do*: Take the window a route runs on.
    *Assert*: The learned one lowers the advertised one, never below the
    smallest window a profile takes.
    """
    # Do
    window = effective_context_window(advertised, learned)

    # Assert
    assert window == effective
