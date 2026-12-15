# Twin: mistralai.vibe.harness.runtime.completion.profile.known_models. Keep both copies identical below this line.
"""Layer 3: facts shipped in the code for models we know, used with no network.

Rows are tried in order and the first match wins, so a specific pattern comes before a
general one. A pattern matches the lowercased model id after its last `/`; a pattern
with a `/` matches the whole lowercased id, for a fact true only on one route prefix.
Rows never carry a threshold; the threshold comes from the user or the rule.
"""

from collections.abc import Sequence
from dataclasses import replace
from fnmatch import fnmatchcase

from .types import (
    NO_REASONING,
    TEXT_AND_IMAGE,
    TEXT_ONLY,
    FixedImageCost,
    KnownModel,
    ReasoningControl,
    ReasoningLevel,
    ReasoningSupport,
)

type KnownModelRow = tuple[tuple[str, ...], KnownModel]

_ALL_LEVELS: tuple[ReasoningLevel, ...] = ("low", "medium", "high", "xhigh", "max")
_CLAUDE_WINDOW = 1_000_000
_CLAUDE_MAX_OUTPUT = 128_000


_SNAPSHOT_DATE = "20" + "[0-9]" * 6


def _claude(*names: str) -> tuple[str, ...]:
    """Match a Claude id, its dated snapshots, and its Vertex and Bedrock forms.

    A Bedrock id prefixes the name with ``anthropic.`` and, for an inference
    profile, a geography (``eu.anthropic.claude-sonnet-5-5``), and may end with
    a version (``-v1:0``), after a snapshot date for most models
    (``anthropic.claude-haiku-4-5-20251001-v1:0``).
    """
    return tuple(
        form
        for name in names
        for form in (
            name,
            f"{name}-{_SNAPSHOT_DATE}",
            f"{name}@{_SNAPSHOT_DATE}",
            f"*anthropic.{name}",
            f"*anthropic.{name}-v[0-9]*",
            f"*anthropic.{name}-{_SNAPSHOT_DATE}-v[0-9]*",
        )
    )


def _claude_model(
    levels: tuple[ReasoningLevel, ...] = _ALL_LEVELS, *, can_turn_off: bool
) -> KnownModel:
    return KnownModel(
        context_window=_CLAUDE_WINDOW,
        max_output_tokens=_CLAUDE_MAX_OUTPUT,
        input_modalities=TEXT_AND_IMAGE,
        reasoning=ReasoningSupport(levels, can_turn_off=can_turn_off),
    )


_OPENAI_TO_XHIGH: tuple[ReasoningLevel, ...] = ("low", "medium", "high", "xhigh")
_OPENAI_PRO = ReasoningSupport(("medium", "high", "xhigh"), can_turn_off=False)
_OPENAI_SNAPSHOT_DATE = "20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]"


def _openai(*names: str) -> tuple[str, ...]:
    """Match an OpenAI id and its dated snapshots."""
    return tuple(
        form for name in names for form in (name, f"{name}-{_OPENAI_SNAPSHOT_DATE}")
    )


def _openai_model(
    context_window: int,
    reasoning: ReasoningSupport | None,
    max_output_tokens: int = 128_000,
) -> KnownModel:
    return KnownModel(
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        input_modalities=TEXT_AND_IMAGE,
        reasoning=reasoning,
    )


_GPT_5_5 = _openai_model(
    1_050_000, ReasoningSupport(_OPENAI_TO_XHIGH, can_turn_off=True)
)

_GEMINI_WINDOW = 1_048_576
_GEMINI_MAX_OUTPUT = 65_536
_GEMINI_LEVELS: tuple[ReasoningLevel, ...] = ("low", "medium", "high")
_GEMINI_TO_XHIGH: tuple[ReasoningLevel, ...] = ("low", "medium", "high", "xhigh")


def _gemini_model(levels: tuple[ReasoningLevel, ...]) -> KnownModel:
    return KnownModel(
        context_window=_GEMINI_WINDOW,
        max_output_tokens=_GEMINI_MAX_OUTPUT,
        input_modalities=TEXT_AND_IMAGE,
        reasoning=ReasoningSupport(levels, can_turn_off=False),
    )


# The most one image costs on these Mistral models: a 1,540-pixel side in 28-pixel
# cells gives 55 rows of 55 image tokens, each row ended by one more token.
_MISTRAL_IMAGE_COST = FixedImageCost(tokens=3_080)
_MISTRAL_MEDIUM_3_5 = KnownModel(
    context_window=262_144,
    input_modalities=TEXT_AND_IMAGE,
    reasoning=ReasoningSupport(("high",), can_turn_off=True),
    image_cost=_MISTRAL_IMAGE_COST,
)
# Mistral Large 2512 has no reasoning and rejects every reasoning effort.
_MISTRAL_LARGE_2512 = KnownModel(
    context_window=262_144,
    input_modalities=TEXT_AND_IMAGE,
    reasoning=NO_REASONING,
    image_cost=_MISTRAL_IMAGE_COST,
)
_MISTRAL_LARGE_4 = KnownModel(
    context_window=1_048_576,
    input_modalities=TEXT_AND_IMAGE,
    reasoning=ReasoningSupport(("low", "medium", "high"), can_turn_off=False),
    image_cost=_MISTRAL_IMAGE_COST,
    # The Mistral API takes up to 100 images in one request for Mistral Large 4.
    max_images=100,
)
# The Mistral API takes up to 85 images in one request for Ministral 8B 2512.
_MINISTRAL_8B_2512 = KnownModel(max_images=85)

# The Mistral API lists this window and no image input for GLM 5.3 and GLM 5.4, and
# lists only the efforts low, high and max.
_GLM_5 = KnownModel(
    context_window=1_048_576,
    input_modalities=TEXT_ONLY,
    reasoning=ReasoningSupport(("low", "high", "max"), can_turn_off=False),
)
# The Mistral API lists the same window with image input for GLM 5.3 Flash, which
# takes the same efforts as GLM 5.3. Its -eu id is a separate model with the same facts.
_GLM_5_3_FLASH = replace(_GLM_5, input_modalities=TEXT_AND_IMAGE)
# A deployment limit, not a model fact: Vibe Code Free's own GLM 5.3 Flash deployment,
# served as -vibe-free, caps its window at 262,144 tokens (its models-config route and
# vLLM max-model-len). It takes images and the same efforts.
_GLM_5_3_FLASH_VIBE_FREE = replace(_GLM_5_3_FLASH, context_window=262_144)
# The Mistral API lists this window and image input for DeepSeek V4.1 Flash, and
# takes the efforts none, low, high, xhigh and max, and up to 20 images in one request.
_DEEPSEEK_V4_1_FLASH = KnownModel(
    context_window=1_048_576,
    input_modalities=TEXT_AND_IMAGE,
    reasoning=ReasoningSupport(("low", "high", "xhigh", "max"), can_turn_off=True),
    max_images=20,
)

KNOWN_MODELS: Sequence[KnownModelRow] = (
    (
        (
            "mistral-medium-3.5",
            "mistral-medium-3-5",
            "mistral-medium-2604",
            "mistral-medium-latest",
            "magistral-medium-latest",
            "mistral-vibe-cli-latest",
            "mistral-vibe-cli-with-tools",
        ),
        _MISTRAL_MEDIUM_3_5,
    ),
    (("mistral-large-4", "mistral-large-4-0"), _MISTRAL_LARGE_4),
    (("mistral-large-2512",), _MISTRAL_LARGE_2512),
    (("ministral-8b-2512",), _MINISTRAL_8B_2512),
    (
        (
            "zai-glm-5-3",
            "zai-glm-5",
            "zai-glm-latest",
            "zai-glm-5-4",
            "zai-glm-5-4-eu",
            "glm-5-4",
        ),
        _GLM_5,
    ),
    (("zai-glm-5-3-flash", "zai-glm-5-3-flash-eu"), _GLM_5_3_FLASH),
    (("zai-glm-5-3-flash-vibe-free",), _GLM_5_3_FLASH_VIBE_FREE),
    (("deepseek-v4-1-flash-1017",), _DEEPSEEK_V4_1_FLASH),
    (_claude("claude-haiku-5-5"), _claude_model(can_turn_off=True)),
    (
        _claude("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-1"),
        _claude_model(can_turn_off=False),
    ),
    (_claude("claude-fable-5"), _claude_model(can_turn_off=False)),
    (
        _claude(
            "claude-opus-5", "claude-sonnet-5", "claude-opus-4-8", "claude-opus-4-7"
        ),
        _claude_model(can_turn_off=True),
    ),
    (
        _claude("claude-opus-4-6", "claude-sonnet-4-6"),
        _claude_model(("low", "medium", "high", "max"), can_turn_off=True),
    ),
    # 200k for claude-sonnet-4-5 is deliberate: its 1M beta is tier-gated/pricier.
    (
        _claude("claude-sonnet-4-5", "claude-haiku-4-5"),
        KnownModel(
            context_window=200_000,
            max_output_tokens=64_000,
            input_modalities=TEXT_AND_IMAGE,
            reasoning=ReasoningSupport(
                ("low", "medium", "high"),
                can_turn_off=True,
                control=ReasoningControl.BUDGET_TOKENS,
            ),
        ),
    ),
    # OpenAI's model pages list these windows, max outputs and reasoning efforts.
    # A model whose page lists no efforts has unknown reasoning. OpenAI's minimal
    # effort has no standard level; low is the lowest one sent.
    (
        _openai("gpt-6-astra", "gpt-6.1-sol"),
        _openai_model(1_050_000, ReasoningSupport(_ALL_LEVELS, can_turn_off=False)),
    ),
    (
        _openai(
            "gpt-6-sol", "gpt-6-luna", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"
        ),
        _openai_model(1_050_000, ReasoningSupport(_ALL_LEVELS, can_turn_off=True)),
    ),
    # A deployment limit, not a model fact: an Azure AI deployment of gpt-5.5 served
    # under the `azure_ai/` route id answers HTTP 500 to any image, in a user or a
    # tool message, so it gets `[Image]` instead. Remove this row once that route
    # answers an image in a user message.
    (_openai("azure_ai/gpt-5.5"), replace(_GPT_5_5, input_modalities=TEXT_ONLY)),
    (_openai("gpt-5.5", "gpt-5.4"), _GPT_5_5),
    (_openai("gpt-5.5-pro", "gpt-5.4-pro"), _openai_model(1_050_000, _OPENAI_PRO)),
    (
        _openai("gpt-5-pro"),
        _openai_model(
            400_000,
            ReasoningSupport(("high",), can_turn_off=False),
            max_output_tokens=272_000,
        ),
    ),
    (
        _openai("gpt-5.2", "gpt-5.4-mini"),
        _openai_model(400_000, ReasoningSupport(_OPENAI_TO_XHIGH, can_turn_off=True)),
    ),
    (_openai("gpt-5.2-pro"), _openai_model(400_000, _OPENAI_PRO)),
    (
        _openai("gpt-5"),
        _openai_model(
            400_000, ReasoningSupport(("low", "medium", "high"), can_turn_off=False)
        ),
    ),
    (
        _openai("gpt-5.6-cyber", "gpt-5-mini", "gpt-5-nano"),
        _openai_model(400_000, None),
    ),
    # Google's Gemini 4 model pages list a unified 1,048,576-token window, a
    # 65,536-token single-segment foreground output limit, image input and thinking
    # levels that cannot be turned off.
    (("gemini-4-neon", "gemini-4-hydrogen"), _gemini_model(_GEMINI_TO_XHIGH)),
    (("gemini-4-carbon", "gemini-4-argon"), _gemini_model(_GEMINI_LEVELS)),
)


# Anthropic checks on these models that a replayed signed thinking block still
# follows the same history, and accepts `thinking.block_binding` to drop a stale
# block instead of failing. Other models reject the field.
_BINDS_THINKING_BLOCKS = _claude(
    "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-1"
)


def binds_thinking_blocks(model: str) -> bool:
    """Whether the model takes Anthropic's `thinking.block_binding` field."""
    name = model.rsplit("/", 1)[-1].lower()
    return any(fnmatchcase(name, pattern) for pattern in _BINDS_THINKING_BLOCKS)


# Anthropic's Opus 4.7+, Sonnet 5+, Haiku 5.5, and Fable models refuse any
# non-default `top_p` with HTTP 400, whether thinking is enabled or not.
_REJECTS_TOP_P = _claude(
    "claude-haiku-5-5",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-fable-5-1",
    "claude-fable-5",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
)


def rejects_top_p(model: str) -> bool:
    """Whether the model refuses `top_p` with HTTP 400."""
    name = model.rsplit("/", 1)[-1].lower()
    return any(fnmatchcase(name, pattern) for pattern in _REJECTS_TOP_P)


def find_known_model(
    model: str, rows: Sequence[KnownModelRow] = KNOWN_MODELS
) -> KnownModel | None:
    """Return the first row matching the model id, or `None`."""
    model_id = model.lower()
    name = model_id.rsplit("/", 1)[-1]
    for patterns, known in rows:
        if any(
            fnmatchcase(model_id if "/" in pattern else name, pattern)
            for pattern in patterns
        ):
            return known
    return None
