# Twin: mistralai.vibe.harness.runtime.completion.profile.reasoning. Keep both copies identical below this line.
"""Reasoning settings: what the user wrote, sent as written.

Any word is a setting. A standard one (off, low, medium, high, xhigh, max) or a
provider's own name for one, which goes through its format's alias table, is read
as that standard setting; any other word is a level of the model's own, kept as
written. The user's setting goes out unchanged, and the provider says whether the
model takes it, except max on a format without a max level (Gemini), which goes
out as the strongest level of a model whose levels are known. Otherwise only a
request of the Harness's own is fit to the model's known levels: the lowest setting is off where the model can stop and its lowest level
where it cannot, and a standard level the model lacks rounds down to the nearest
one it has. Each adapter then sends the setting through its format's row of
`REASONING_WIRE_VALUES`, and a word that row lacks as written; nothing else maps
reasoning.
"""

import logging
from collections.abc import Mapping
from types import MappingProxyType

from .types import (
    REASONING_LEVELS,
    REASONING_LOWEST,
    REASONING_OFF,
    REASONING_SETTINGS,
    ProfileError,
    ReasoningControl,
    ReasoningLevel,
    ReasoningSetting,
    ReasoningSupport,
    RequestReasoning,
    WireFormat,
)

_logger = logging.getLogger(__name__)

_OPENAI_ALIASES: Mapping[str, ReasoningSetting] = {"none": "off", "minimal": "low"}

REASONING_ALIASES: Mapping[WireFormat, Mapping[str, ReasoningSetting]] = (
    MappingProxyType(
        {
            WireFormat.MISTRAL: MappingProxyType({"none": "off"}),
            WireFormat.OPENAI_CHAT: MappingProxyType(_OPENAI_ALIASES),
            WireFormat.OPENAI_RESPONSES: MappingProxyType(_OPENAI_ALIASES),
            WireFormat.ANTHROPIC: MappingProxyType({"disabled": "off"}),
            WireFormat.OLLAMA: MappingProxyType({"false": "off", "true": "medium"}),
            WireFormat.GEMINI: MappingProxyType({"minimal": "off"}),
        }
    )
)


def parse_reasoning(raw: str, wire: WireFormat) -> ReasoningSetting:
    """Read a standard setting or the format's own name for one; keep any other
    word as written, for the provider to judge.
    """
    written = raw.strip()
    if not written:
        raise ProfileError("a reasoning setting is a word; leave it unset instead")
    name = written.lower()
    if name in REASONING_SETTINGS:
        return name
    return REASONING_ALIASES[wire].get(name, written)


def fit_reasoning(
    setting: ReasoningSetting, support: ReasoningSupport
) -> ReasoningSetting:
    """Fit a setting to the model's levels; refuse off on a model that always reasons.

    A model without reasoning takes only off, which then goes out as no field.
    """
    if not support.levels and setting != REASONING_OFF:
        raise ProfileError(
            "this model has no reasoning setting; leave reasoning unset or set it to off"
        )
    if setting == REASONING_OFF:
        if support.can_turn_off:
            return REASONING_OFF
        raise ProfileError(
            "reasoning cannot be turned off on this model; set one of its levels: "
            + ", ".join(support.levels)
        )
    if setting in support.levels or setting not in REASONING_LEVELS:
        return setting
    rank = REASONING_LEVELS.index(setting)
    at_or_below: list[ReasoningLevel] = [
        level
        for level in support.levels
        if level in REASONING_LEVELS and REASONING_LEVELS.index(level) <= rank
    ]
    return at_or_below[-1] if at_or_below else support.levels[0]


type ReasoningWireValue = str | bool

_EFFORT_WIRE: Mapping[ReasoningSetting, ReasoningWireValue] = MappingProxyType(
    {
        "off": "none",
        "low": "low",
        "medium": "medium",
        "high": "high",
        "xhigh": "xhigh",
        "max": "max",
    }
)

# The wire value of each standard setting, per format. Anthropic's off means no
# thinking block; Ollama's `think` takes a boolean or low, medium and high;
# Gemini's lowest `thinkingLevel` is `minimal`, which thinks the least it can, and
# it has no `max`: `wire_reasoning` sends a known model's strongest level, and this
# row's `high`, which every Gemini model takes, for another. A level outside a row
# goes out as written in every format.
REASONING_WIRE_VALUES: Mapping[
    WireFormat, Mapping[ReasoningSetting, ReasoningWireValue]
] = MappingProxyType(
    {
        WireFormat.MISTRAL: _EFFORT_WIRE,
        WireFormat.OPENAI_CHAT: _EFFORT_WIRE,
        WireFormat.OPENAI_RESPONSES: _EFFORT_WIRE,
        WireFormat.ANTHROPIC: MappingProxyType(
            {
                "off": False,
                "low": "low",
                "medium": "medium",
                "high": "high",
                "xhigh": "xhigh",
                "max": "max",
            }
        ),
        WireFormat.OLLAMA: MappingProxyType(
            {
                "off": False,
                "low": "low",
                "medium": "medium",
                "high": "high",
                "xhigh": "high",
                "max": "high",
            }
        ),
        WireFormat.GEMINI: MappingProxyType(
            {**_EFFORT_WIRE, "off": "minimal", "max": "high"}
        ),
    }
)

# Formats whose off value only a model known to reason accepts; a model without
# reasoning may reject the field, so off is left out for it.
_OFF_NEEDS_KNOWN_REASONING = frozenset(
    {WireFormat.MISTRAL, WireFormat.OPENAI_CHAT, WireFormat.OPENAI_RESPONSES}
)
# Formats whose off value some reasoning models refuse (Gemini Pro refuses its
# `minimal`): on a model whose levels are unknown, off goes out only when the
# route sets it.
_OFF_ONLY_WHEN_ROUTED = frozenset({WireFormat.GEMINI})
# Formats without a max level: max goes out as the strongest level of a model whose
# levels are known (xhigh on Gemini 4 Neon), else as the format's row says.
_MAX_FITS_KNOWN_LEVELS = frozenset({WireFormat.GEMINI})

# Thinking budgets of models that take a token budget instead of an effort. A
# level outside this table has no budget, so a request at it does not think.
THINKING_BUDGET_TOKENS: Mapping[ReasoningLevel, int] = MappingProxyType(
    {"low": 4_096, "medium": 16_384, "high": 32_000, "xhigh": 32_000, "max": 32_000}
)
# The smallest thinking budget the Anthropic API accepts.
MIN_THINKING_BUDGET_TOKENS = 1_024


def request_reasoning(
    wire: WireFormat,
    configured: ReasoningSetting | None,
    support: ReasoningSupport | None,
    requested: RequestReasoning | None = None,
) -> ReasoningSetting | None:
    """The setting one request sends, or `None` to leave the field out.

    - The route's setting, the user's choice, goes out as written: the provider
      says whether the model takes it.
    - A request's own setting (a compaction asking for the lowest or for off) is
      fit to the model's known levels.
    - Off goes out only where it means something: to a model known to reason, or,
      on effort formats, never to a model whose reasoning is unknown unless the
      route reasons, and on Gemini, unless the route sets off. A model known to
      have no reasoning gets no field for off, and one that always reasons gets
      its lowest level, as its API refuses off.
    """
    no_reasoning = support is not None and not support.levels
    if requested == REASONING_LOWEST:
        return None if no_reasoning else _lowest_reasoning(wire, configured, support)
    if requested is not None and support is not None:
        return None if no_reasoning else fit_reasoning(requested, support)
    setting = configured if requested is None else requested
    if setting is None:
        return None
    if setting == REASONING_OFF:
        if no_reasoning:
            return None
        if support is not None and not support.can_turn_off:
            return _lowest_reasoning(wire, configured, support)
        if (
            support is None
            and wire in _OFF_NEEDS_KNOWN_REASONING
            and configured in (None, REASONING_OFF)
        ):
            return None
        if (
            support is None
            and wire in _OFF_ONLY_WHEN_ROUTED
            and configured != REASONING_OFF
        ):
            return None
    return setting


def takes_reasoning_input(
    wire: WireFormat,
    configured: ReasoningSetting | None,
    support: ReasoningSupport | None,
    requested: RequestReasoning | None = None,
) -> bool:
    """Whether a request may carry the conversation's earlier reasoning back.

    A model known to reason takes it, and a model without reasoning rejects it. A
    model with unknown reasoning takes it only when the request asks it to reason:
    one that is sent no effort may reject reasoning input, as a model the Session
    moved to from a reasoning model does.
    """
    if support is not None:
        return bool(support.levels)
    return request_reasoning(wire, configured, None, requested) not in (
        None,
        REASONING_OFF,
    )


def takes_signed_reasoning_input(
    wire: WireFormat,
    configured: ReasoningSetting | None,
    support: ReasoningSupport | None,
    requested: RequestReasoning | None = None,
    *,
    signed_thinking_blocks: bool = False,
) -> bool:
    """Whether a request may carry signed thinking metadata back.

    Only Mistral-wire models whose compiled profile marks ``signed_thinking_blocks``
    accept ``ThinkChunk.signature``, and only while reasoning is active for the
    request (never when the resolved setting is ``None`` or ``off``).
    """
    if wire is not WireFormat.MISTRAL or not signed_thinking_blocks:
        return False
    if not takes_reasoning_input(wire, configured, support, requested):
        return False
    return request_reasoning(wire, configured, support, requested) not in (
        None,
        REASONING_OFF,
    )


def _lowest_reasoning(
    wire: WireFormat,
    configured: ReasoningSetting | None,
    support: ReasoningSupport | None,
) -> ReasoningSetting | None:
    """The least reasoning a model takes: off where it can stop, else its lowest level.

    With unknown levels it is off, under the same rule as a request asking for off:
    a model known to always reason has a row with its levels.
    """
    if support is None:
        return request_reasoning(wire, configured, None, REASONING_OFF)
    if support.can_turn_off:
        return REASONING_OFF
    _logger.debug(
        "the model cannot turn reasoning off; the request uses its lowest level, %s",
        support.levels[0],
    )
    return support.levels[0]


def reasoning_wire_value(
    wire: WireFormat, setting: ReasoningSetting
) -> ReasoningWireValue:
    """The value a format's reasoning field carries for a setting."""
    return REASONING_WIRE_VALUES[wire].get(setting, setting)


def wire_reasoning(
    wire: WireFormat,
    configured: ReasoningSetting | None,
    support: ReasoningSupport | None,
    requested: RequestReasoning | None = None,
) -> ReasoningWireValue | None:
    """The reasoning field value one request sends, or `None` to leave it out."""
    setting = request_reasoning(wire, configured, support, requested)
    if setting is None:
        return None
    if (
        setting == "max"
        and wire in _MAX_FITS_KNOWN_LEVELS
        and support is not None
        and support.levels
    ):
        setting = fit_reasoning(setting, support)
    return reasoning_wire_value(wire, setting)


def thinking_budget_fits(max_tokens: int) -> bool:
    """Whether a request's `max_tokens` leaves room for the smallest thinking budget."""
    return max_tokens > MIN_THINKING_BUDGET_TOKENS


def thinking_budget_tokens(level: ReasoningLevel, max_tokens: int) -> int | None:
    """The thinking budget of a level, kept below the request's `max_tokens`;
    `None` for a level without one.
    """
    budget = THINKING_BUDGET_TOKENS.get(level)
    if budget is None:
        return None
    return max(MIN_THINKING_BUDGET_TOKENS, min(budget, max_tokens - 1))


def anthropic_thinking_fields(
    setting: ReasoningSetting | None, support: ReasoningSupport | None, max_tokens: int
) -> dict[str, dict[str, object]]:
    """The thinking fields of an Anthropic request.

    Off disables thinking on a model known to reason, since some models think when
    the field is left out; one that cannot stop gets it too, so its API refuses the
    setting rather than the model thinking under an off. On a model whose reasoning
    is unknown, off sends no field. Models that take a budget get one below
    `max_tokens`; the others think adaptively at the setting's effort, with a
    summary of their thinking. A budget model whose `max_tokens` leaves no room for
    the smallest budget, or set to a level without a budget, does not think.
    """
    if setting == REASONING_OFF and support is not None and support.levels:
        return {"thinking": {"type": "disabled"}}
    if setting is None or setting == REASONING_OFF:
        return {}
    if uses_budget_tokens(support):
        budget = thinking_budget_tokens(setting, max_tokens)
        if budget is None or not thinking_budget_fits(max_tokens):
            return {}
        return {"thinking": {"type": "enabled", "budget_tokens": budget}}
    return {
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {
            "effort": reasoning_wire_value(WireFormat.ANTHROPIC, setting)
        },
    }


def uses_budget_tokens(support: ReasoningSupport | None) -> bool:
    """Whether the model takes a thinking budget rather than an effort."""
    return support is not None and support.control is ReasoningControl.BUDGET_TOKENS
