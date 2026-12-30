# Twin: mistralai.vibe.harness.runtime.completion.profile.known_models. Keep both copies identical below this line.
"""Layer 3: facts shipped in the code for models we know, used with no network.

Rows are tried in order and the first match wins, so a specific pattern comes before a
general one. A pattern matches the lowercased model id after its last `/`; a pattern
with a `/` matches the whole lowercased id, for a fact true only on one route prefix.
Rows never carry a threshold; the threshold comes from the user or the rule.
"""

from collections.abc import Mapping, Sequence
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
    WireFormat,
)

type KnownModelRow = tuple[tuple[str, ...], KnownModel]
# Model id patterns, and the most images the Mistral API takes in one request for them.
type MistralApiImageRow = tuple[tuple[str, ...], int]

_ALL_LEVELS: tuple[ReasoningLevel, ...] = ("low", "medium", "high", "xhigh", "max")
_CLAUDE_WINDOW = 1_000_000
_CLAUDE_MAX_OUTPUT = 128_000
# Anthropic: "100 for each request on the API, for models with a 200k-token context
# window" and "600 for each request on the API, for all other models"
# (docs.anthropic.com/en/docs/build-with-claude/vision). Claude refuses the same
# count on every host, a gateway included.
_CLAUDE_SMALL_WINDOW = 200_000
_CLAUDE_MAX_IMAGES = 100
_CLAUDE_LARGE_WINDOW_MAX_IMAGES = 600
# OpenAI: "Up to 1,500 images per request"
# (developers.openai.com/api/docs/guides/images-vision). Azure documents 50 for
# GPT-4o and GPT-4.1; a refusal there shows in the logs, and the value can go down.
_OPENAI_MAX_IMAGES = 1_500
# Google: the Gemini API takes "a maximum of 3,600 image files per request"
# (ai.google.dev/gemini-api/docs/image-understanding), and Vertex AI "Maximum images
# per prompt: 3,000 (images and documents combined)" for each Gemini 4 model. 3,000
# is the count that every host accepts.
_GEMINI_MAX_IMAGES = 3_000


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
    levels: tuple[ReasoningLevel, ...] = _ALL_LEVELS,
    *,
    can_turn_off: bool,
    context_window: int = _CLAUDE_WINDOW,
    max_output_tokens: int = _CLAUDE_MAX_OUTPUT,
    control: ReasoningControl = ReasoningControl.EFFORT,
) -> KnownModel:
    """A Claude row, with Anthropic's image count for the row's own window: 100 up
    to 200,000 tokens, 600 above. A window set in a route's config does not change it.
    """
    return KnownModel(
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        input_modalities=TEXT_AND_IMAGE,
        reasoning=ReasoningSupport(levels, can_turn_off=can_turn_off, control=control),
        max_images=(
            _CLAUDE_MAX_IMAGES
            if context_window <= _CLAUDE_SMALL_WINDOW
            else _CLAUDE_LARGE_WINDOW_MAX_IMAGES
        ),
        signed_thinking_blocks=True,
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
        max_images=_OPENAI_MAX_IMAGES,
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
        max_images=_GEMINI_MAX_IMAGES,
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
    max_images=100,
    picks_own_sampling=True,
)
_MISTRAL_5_IDS: tuple[str, ...] = (
    "mistral-5-flash",
    "mistral-5-0-flash",
    "mistral-flash-5-0",
    "mistral-flash-5-0-2",
    "mistral-5-nano",
    "mistral-5-0-nano",
    "mistral-nano-5-0",
    "mistral-nano-5-0-2",
    "nemochonk-nano-95b-a7b-preview",
)
_MISTRAL_5 = KnownModel(
    context_window=1_048_576,
    input_modalities=TEXT_AND_IMAGE,
    reasoning=ReasoningSupport(("low", "high", "max"), can_turn_off=False),
    image_cost=_MISTRAL_IMAGE_COST,
    max_images=100,
    picks_own_sampling=True,
)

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
# takes the efforts none, low, high, xhigh and max.
_DEEPSEEK_V4_1_FLASH = KnownModel(
    context_window=1_048_576,
    input_modalities=TEXT_AND_IMAGE,
    reasoning=ReasoningSupport(("low", "high", "xhigh", "max"), can_turn_off=True),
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
    # No facts of its own: a card that names Ministral 8B 2512 must find a row, or the
    # alias's row (Mistral Large 4's reasoning and picked sampling, say) would apply to
    # it. Its image count is the Mistral API's, in `MISTRAL_API_MAX_IMAGES`.
    (("ministral-8b-2512",), KnownModel()),
    (_MISTRAL_5_IDS, _MISTRAL_5),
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
    (
        (
            "zai-glm-5-3-flash",
            "zai-glm-5-3-flash-eu",
            "glm-5.3-flash",
            "glm-5.3-flash-eu",
        ),
        _GLM_5_3_FLASH,
    ),
    (("zai-glm-5-3-flash-vibe-free",), _GLM_5_3_FLASH_VIBE_FREE),
    (
        (
            "deepseek-v4-1-flash-1017",
            "deepseek-v4.1-flash",
            "deepseek-v4.1-flash-[0-9][0-9][0-9][0-9]",
        ),
        _DEEPSEEK_V4_1_FLASH,
    ),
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
        _claude_model(
            ("low", "medium", "high"),
            can_turn_off=True,
            context_window=200_000,
            max_output_tokens=64_000,
            control=ReasoningControl.BUDGET_TOKENS,
        ),
    ),
    # OpenAI's model pages list these windows, max outputs and reasoning efforts.
    # A model whose page lists no efforts has unknown reasoning. OpenAI's minimal
    # effort has no standard level; low is the lowest one sent.
    (
        _openai("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6-astra", "gpt-6.1-sol"),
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
    # Google's Gemini 4 and Gemini Helium model pages list a unified 1,048,576-token
    # window, a 65,536-token single-segment foreground output limit, image input and
    # thinking levels that cannot be turned off.
    (
        ("gemini-4-neon", "gemini-4-hydrogen", "gemini-helium"),
        _gemini_model(_GEMINI_TO_XHIGH),
    ),
    (("gemini-4-carbon", "gemini-4-argon"), _gemini_model(_GEMINI_LEVELS)),
)


# The Mistral provider's own table: the most images the Mistral API takes in one
# request for a model, where its route sets a `max_number_images` above the default
# 8. Another Mistral server, such as a self-hosted install, can keep 8 for the same
# model, so only a route on the `mistral` format to Mistral's public API reads it.
MISTRAL_API_MAX_IMAGES: Sequence[MistralApiImageRow] = (
    (("deepseek-v4-1-flash-1017",), 20),
    (("ministral-8b-2512",), 85),
)

# The most images one request may hold when nothing about the model or its route
# states a limit, by the wire format of the route's adapter. Anthropic takes 100
# images on a model with a 200k-token window and 600 on any other, so 100 is never
# refused; Bedrock and Vertex Anthropic configs speak this format too. A server on any
# other format can serve any model, so it takes 8, the smallest count every provider
# takes. Private on purpose: a custom provider takes its wire format's count, or the
# route's `max_images`.
_DEFAULT_MAX_IMAGES: Mapping[WireFormat, int] = {
    WireFormat.ANTHROPIC: 100,
    WireFormat.MISTRAL: 8,
    WireFormat.OPENAI_CHAT: 8,
    WireFormat.OPENAI_RESPONSES: 8,
    WireFormat.OLLAMA: 8,
    WireFormat.GEMINI: 8,
}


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
    return _find_row(model, rows)


INSTRUCTION_BUNDLES = ((_MISTRAL_5_IDS, "mistral_5"),)


def instruction_bundle(model: str) -> str | None:
    return _find_row(model, INSTRUCTION_BUNDLES)


def mistral_api_max_images(
    model: str, rows: Sequence[MistralApiImageRow] = MISTRAL_API_MAX_IMAGES
) -> int | None:
    """The most images the Mistral API takes in one request for the model, or `None`."""
    return _find_row(model, rows)


def default_max_images(wire: WireFormat) -> int:
    """The most images one request on `wire` may hold when no other source states it."""
    return _DEFAULT_MAX_IMAGES[wire]


def _find_row[T](model: str, rows: Sequence[tuple[tuple[str, ...], T]]) -> T | None:
    model_id = model.lower()
    name = model_id.rsplit("/", 1)[-1]
    for patterns, value in rows:
        if any(
            fnmatchcase(model_id if "/" in pattern else name, pattern)
            for pattern in patterns
        ):
            return value
    return None
