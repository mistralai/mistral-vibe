"""The ``compact_context`` tool: the agent asks for its context to be compacted.

Compaction runs between turns and a tool call runs inside one, so the tool
only records the request. The session compacts once the turn that made it has
completed, as a ``/compact`` from the user would.
"""

from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field

COMPACT_CONTEXT_TOOL_NAME = "compact_context"

COMPACT_CONTEXT_TOOL_DESCRIPTION = """\
Compact this session's context when the user explicitly asks you to: its \
history is replaced by a summary. The compaction runs once your current turn \
has ended, not during it, so finish your reply (say that the context is being \
compacted) and stop; do not keep working or call other tools meanwhile. Do \
not use it on your own initiative: the context is compacted automatically \
when it fills up. A turn that is interrupted or fails does not compact."""


class CompactContextArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    extra_instructions: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "What the summary must keep or focus on, when the user said so. "
            "Leave it out otherwise."
        ),
    )


class CompactContextResult(BaseModel):
    message: str


class CompactContextError(Exception):
    pass


type ContextCompactionParker = Callable[[str, str], None]


def run_compact_context(
    args: CompactContextArgs, *, session_id: str, park: ContextCompactionParker
) -> CompactContextResult:
    park(session_id, args.extra_instructions or "")
    return CompactContextResult(
        message=(
            "The context will be compacted once this turn ends. Finish your "
            "reply now and stop: do not call other tools."
        )
    )


__all__ = [
    "COMPACT_CONTEXT_TOOL_DESCRIPTION",
    "COMPACT_CONTEXT_TOOL_NAME",
    "CompactContextArgs",
    "CompactContextError",
    "CompactContextResult",
    "ContextCompactionParker",
    "run_compact_context",
]
