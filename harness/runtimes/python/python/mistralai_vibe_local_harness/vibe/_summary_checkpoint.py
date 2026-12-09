# ruff: noqa: I002 -- new modules here do without postponed annotations.
"""The details of a ``summary`` checkpoint in a Session's public history.

A summary replaces one side of a user message with a summary of it. The
checkpoint that stands for the replaced part carries these details; every
reader of a summary checkpoint reads them through this model.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic.alias_generators import to_camel

type SummaryScope = Literal["from_here", "up_to_here"]
"""Which side of the user message a summary stands for.

``from_here``: the message and everything after it; the checkpoint ends the
history. ``up_to_here``: everything before the message's turn; the checkpoint
starts the history and the message's turn and what follows stay.
"""

SUMMARY_CHECKPOINT_KIND = "summary"


class SummaryCheckpointDetails(BaseModel):
    """The ``details`` of a ``summary`` checkpoint.

    ``entry_id`` names the user message the conversation was cut at and
    ``summary`` is the summary shown to the user.
    """

    # Fields a later build adds are ignored, so an older reader still reads it.
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,
        frozen=True,
    )

    entry_id: str
    summary: str
    scope: SummaryScope


@dataclass(frozen=True, slots=True)
class SummaryCheck:
    """What a summary around a user message is to be written from.

    ``last_entry_id`` is the public history's last entry, which the summary
    expects to find unchanged. ``model_context`` holds, oldest first, the text
    of the model context messages the summary replaces that the public history
    does not show, such as the handoff summary a compaction left: the summary
    must carry them too, or the cut loses them.
    """

    last_entry_id: str | None
    model_context: tuple[str, ...]


def summary_checkpoint_details(
    entry: Mapping[str, object],
) -> SummaryCheckpointDetails | None:
    """The details of the public history entry ``entry`` if it is a summary checkpoint.

    None for any other entry, and for a summary checkpoint whose details do
    not validate.
    """
    if (
        entry.get("type") != "checkpoint"
        or entry.get("kind") != SUMMARY_CHECKPOINT_KIND
    ):
        return None
    try:
        return SummaryCheckpointDetails.model_validate(entry.get("details"))
    except ValidationError:
        return None


__all__ = [
    "SUMMARY_CHECKPOINT_KIND",
    "SummaryCheck",
    "SummaryCheckpointDetails",
    "SummaryScope",
    "summary_checkpoint_details",
]
