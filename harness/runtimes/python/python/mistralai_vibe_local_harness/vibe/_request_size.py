"""How large a model request is: in bytes as sent, or as the cost of building it."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from functools import cached_property
import json

from mistralai_vibe_local_harness.protocol import (
    RustAudioContentBlock,
    RustBlobResourceContents,
    RustEmbeddedResourceContentBlock,
    RustImageContentBlock,
    RustMessage,
    RustModelToolCallPart,
    RustReasoningPart,
    RustReasoningRedactedContent,
    RustTextContentBlock,
    RustTextResourceContents,
    RustToolDefinition,
)

# Building a generic provider's request body, measured on a laptop: about 2.5 us
# per message whatever its text, 0.1 us per extra content part, 1.8 us per KB of
# text and 7 us per KB of tool schema. A thread hop costs about 60 us, so a
# request worth twice that moves off the event loop.
_BUILD_US_PER_MESSAGE = 2.5
_BUILD_US_PER_PART = 0.1
_BUILD_US_PER_TEXT_CHARACTER = 1.8 / 1024
_BUILD_US_PER_SCHEMA_CHARACTER = 7.0 / 1024
_OFF_LOOP_BUILD_US = 120.0
# Building the Mistral SDK's request models through type adapters made once:
# about 2.1 us per message and 5 us per tool, plus 16 us per MB of content that
# joining parts or encoding images copies (a lone text block is not copied).
# Left to the SDK, the same build costs about 300 us more on every call, well
# past _OFF_LOOP_BUILD_US: it makes its type adapters again each time. So the
# SDK is always handed models, built off the loop only when this cost calls
# for it.
_SDK_BUILD_US_PER_MESSAGE = 2.1
_SDK_BUILD_US_PER_TOOL = 5.0
_SDK_BUILD_US_PER_CONTENT_CHARACTER = 16.0 / 1024**2
# What a JSON number, boolean or null adds to a payload, in characters.
_JSON_SCALAR_CHARACTERS = 8


class ToolCatalogue(tuple[RustToolDefinition, ...]):
    """A Session's tools; their size is measured on first use and kept, as a
    Session keeps its catalogue from call to call.
    """

    @classmethod
    def of(cls, tools: Iterable[RustToolDefinition]) -> ToolCatalogue:
        return tools if isinstance(tools, ToolCatalogue) else cls(tools)

    @cached_property
    def characters(self) -> int:
        return tool_catalogue_characters(self)


def tool_catalogue_characters(tools: Sequence[RustToolDefinition]) -> int:
    return sum(
        len(tool.name) + len(tool.description) + len(json.dumps(tool.parameters))
        for tool in tools
    )


def costly_to_build(messages: Sequence[RustMessage], tools: ToolCatalogue) -> bool:
    """Whether building a generic request for these costs more on the event loop
    than a thread hop does. Counting stops once the answer is known.
    """
    return _costs_more_than_a_hop(
        messages,
        tools.characters * _BUILD_US_PER_SCHEMA_CHARACTER,
        per_message=_BUILD_US_PER_MESSAGE,
        per_character=_BUILD_US_PER_TEXT_CHARACTER,
    )


def costly_to_build_for_the_sdk(messages: Sequence[RustMessage], tools: int) -> bool:
    """Whether building the Mistral SDK's models for these costs more on the
    event loop than a thread hop does.
    """
    return _costs_more_than_a_hop(
        messages,
        tools * _SDK_BUILD_US_PER_TOOL,
        per_message=_SDK_BUILD_US_PER_MESSAGE,
        per_character=_SDK_BUILD_US_PER_CONTENT_CHARACTER,
    )


def _costs_more_than_a_hop(
    messages: Sequence[RustMessage],
    cost: float,
    *,
    per_message: float,
    per_character: float,
) -> bool:
    for message in messages:
        if cost > _OFF_LOOP_BUILD_US:
            return True
        cost += per_message + len(message.content) * _BUILD_US_PER_PART
        cost += sum(_part_text_size(part) for part in message.content) * per_character
    return cost > _OFF_LOOP_BUILD_US


def request_json_bytes(
    messages: Iterable[RustMessage], tools: Iterable[RustToolDefinition]
) -> int:
    """The UTF-8 JSON size of the messages and tools, exactly."""
    return sum(len(message.model_dump_json().encode()) for message in messages) + sum(
        len(tool.model_dump_json().encode()) for tool in tools
    )


def _part_text_size(part: object) -> int:
    match part:
        case (
            RustTextContentBlock(text=value)
            | RustImageContentBlock(data=value)
            | RustAudioContentBlock(data=value)
            | RustEmbeddedResourceContentBlock(
                resource=RustTextResourceContents(text=value)
                | RustBlobResourceContents(blob=value)
            )
        ):
            return len(value)
        case RustModelToolCallPart(arguments=arguments):
            return len(arguments.raw)
        case RustReasoningPart(content=content, meta=meta):
            return _json_size(meta) + sum(
                len(item.data)
                if isinstance(item, RustReasoningRedactedContent)
                else len(item.text)
                for item in content
            )
        case _:
            return 0


def _json_size(value: object) -> int:
    match value:
        case str():
            return len(value)
        case dict():
            return sum(len(str(key)) + _json_size(item) for key, item in value.items())
        case list():
            return sum(map(_json_size, value))
        case _:
            return _JSON_SCALAR_CHARACTERS


__all__ = [
    "ToolCatalogue",
    "costly_to_build",
    "costly_to_build_for_the_sdk",
    "request_json_bytes",
    "tool_catalogue_characters",
]
