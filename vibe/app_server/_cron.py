from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal, final

from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator

from vibe.app_server._loop_schedule import ScheduledLoopSchedule
from vibe.app_server._unified_scheduled_loops import (
    LoopOrigin,
    ScheduledLoopConflictError,
    ScheduledPrompt,
    UnifiedScheduledLoops,
    loop_schedule,
)
from vibe.core.loop import MAX_INTERVAL_SECONDS, MIN_INTERVAL_SECONDS, LoopError

CRON_TOOL_NAME = "cron"
CRON_TOOL_DESCRIPTION = """Schedule recurring prompts at an interval (integer seconds, from 30 to \
31536000, a year) or a standard five-field cron expression in the local timezone. List, update a prompt \
and/or schedule by ID, cancel by ID, or clear schedules. Omit prompt or schedule \
on update to keep it unchanged; an update names the loop as you last listed it, and \
fails if it changed since: list again and retry. Every agent has its own schedules: you see and manage only \
yours, and each prompt is sent back to you. At most 50 schedules per agent, \
persisted across resumes. Prompts run only while the session is live and you are \
idle; missed runs are not caught up. \
Write each prompt in two parts: a short title on the first line naming the loop \
(a few words, not a full sentence), then a line break, then the full instruction. \
The full instruction is shown to the user as-is every time the loop fires, so \
write it as a clear, human-readable instruction and avoid internal shorthand or \
model-facing notes. The first line is displayed in the UI as the loop's name."""

PROMPT_FIELD_DESCRIPTION = (
    "The prompt to run on every fire, in two parts: a short title on the first "
    "line naming the loop (a few words, not a full sentence), then a line break, "
    "then the full instruction, written as a clear, human-readable text for the "
    "user reading it in the transcript. The first line is displayed in the UI as "
    "the loop's name."
)


@final
class ScheduleArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["schedule"]
    interval_seconds: int = Field(
        ge=MIN_INTERVAL_SECONDS, le=MAX_INTERVAL_SECONDS, strict=True
    )
    prompt: str = Field(min_length=1, description=PROMPT_FIELD_DESCRIPTION)


@final
class ScheduleCronArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["schedule_cron"]
    cron: str = Field(
        min_length=1,
        description="Standard five-field cron expression: minute hour day month weekday",
    )
    prompt: str = Field(min_length=1, description=PROMPT_FIELD_DESCRIPTION)


@final
class UpdateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["update"]
    id: str = Field(min_length=1)
    prompt: str | None = Field(
        default=None, min_length=1, description=PROMPT_FIELD_DESCRIPTION
    )
    schedule: ScheduledLoopSchedule | None = Field(
        default=None,
        description=(
            "Replacement recurrence: set interval_seconds and cron, with exactly "
            "one non-null. Omit to keep the current schedule and next fire time. "
            "A changed schedule starts from the current time. A changed "
            "interval_seconds must be at most 365 days (31536000); an interval "
            "stored longer can be kept by sending it unchanged."
        ),
    )
    expected_prompt: str = Field(
        min_length=1,
        description=(
            "The loop's prompt exactly as the last list, schedule or update "
            "result returned it. A loop changed since fails the update."
        ),
    )
    expected_schedule: ScheduledLoopSchedule = Field(
        description=(
            "The loop's interval_seconds and cron exactly as the last list, "
            "schedule or update result returned them (cron null for an interval)."
        )
    )

    @model_validator(mode="after")
    def validate_update(self) -> UpdateArgs:
        if self.prompt is None and self.schedule is None:
            raise ValueError("Update requires prompt and/or schedule.")
        return self


@final
class ListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["list"]


@final
class CancelArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["cancel"]
    id: str = Field(min_length=1)


@final
class ClearArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["clear"]


class CronArgs(
    RootModel[
        Annotated[
            ScheduleArgs
            | ScheduleCronArgs
            | ListArgs
            | CancelArgs
            | ClearArgs
            | UpdateArgs,
            Field(discriminator="action"),
        ]
    ]
):
    pass


_CRON_ACTIONS: tuple[type[BaseModel], ...] = (
    ScheduleArgs,
    ScheduleCronArgs,
    ListArgs,
    CancelArgs,
    ClearArgs,
    UpdateArgs,
)


def cron_operation(arguments: Mapping[str, object]) -> str:
    """The `vibe.schedule.done` operation of a cron call, `unknown` for no action."""
    match arguments.get("action"):
        case "schedule" | "schedule_cron":
            return "create"
        case "update":
            return "update"
        case "list":
            return "list"
        case "cancel":
            return "delete"
        case "clear":
            return "clear"
        case _:
            return "unknown"


_ANNOTATIONS = frozenset({"title", "description", "default"})


def _alternatives(schema: dict[str, Any]) -> list[dict[str, Any]]:
    """The values a property accepts, as `anyOf` members without annotations."""
    core = {key: value for key, value in schema.items() if key not in _ANNOTATIONS}
    return list(core["anyOf"]) if core.keys() == {"anyOf"} else [core]


def _merged_property(name: str, schemas: list[dict[str, Any]]) -> dict[str, Any]:
    """One property for every action that has it, accepting each one's values."""
    if all(schema == schemas[0] for schema in schemas):
        return schemas[0]
    descriptions = {schema.get("description") for schema in schemas}
    if len(descriptions) > 1:
        raise ValueError(
            f"Actions describe the argument `{name}` differently; give it one "
            "description or rename it."
        )
    alternatives: list[dict[str, Any]] = []
    for schema in schemas:
        alternatives.extend(
            alternative
            for alternative in _alternatives(schema)
            if alternative not in alternatives
        )
    merged: dict[str, Any] = (
        alternatives[0] if len(alternatives) == 1 else {"anyOf": alternatives}
    )
    description = descriptions.pop()
    return merged if description is None else {**merged, "description": description}


def action_input_schema(
    variants: Sequence[type[BaseModel]], *, action_description: str
) -> dict[str, Any]:
    """One object schema for a union discriminated on `action`.

    Model APIs refuse `oneOf` and `anyOf` at a tool schema's top level, so the
    variants' arguments are listed side by side. An argument several actions
    share accepts the values of each, and must be described the same way.
    """
    collected: dict[str, list[dict[str, Any]]] = {}
    definitions: dict[str, Any] = {}
    actions: list[str] = []
    for args_type in variants:
        variant_schema = args_type.model_json_schema(by_alias=False)
        for name, definition in variant_schema.get("$defs", {}).items():
            if definitions.setdefault(name, definition) != definition:
                raise ValueError(f"Actions define `{name}` differently.")
        variant_properties = variant_schema["properties"]
        actions.append(variant_properties["action"]["const"])
        for name, value in variant_properties.items():
            if name != "action":
                collected.setdefault(name, []).append(value)
    properties = {
        name: _merged_property(name, schemas) for name, schemas in collected.items()
    }

    return {
        "type": "object",
        "$defs": definitions,
        "properties": {
            "action": {
                "type": "string",
                "enum": actions,
                "description": action_description,
            },
            **properties,
        },
        "required": ["action"],
        "additionalProperties": False,
    }


def cron_input_schema() -> dict[str, Any]:
    return action_input_schema(
        _CRON_ACTIONS,
        action_description=(
            "schedule requires interval_seconds and prompt; schedule_cron "
            "requires cron and prompt; cancel requires id; update requires id, "
            "expected_prompt and expected_schedule (the loop as you last listed "
            "it) and at least one of prompt or schedule. Omitted or null fields "
            "stay unchanged."
        ),
    )


class CronLoop(BaseModel):
    """A loop as the tool reports it. An update sends back `prompt` as its
    expected_prompt, and `interval_seconds` with `cron` as its expected_schedule.
    """

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: str
    prompt: str
    interval_seconds: int | None
    cron: str | None
    next_fire_at: float
    created_at: float
    paused: bool = False

    @classmethod
    def of(cls, loop: ScheduledPrompt) -> CronLoop:
        return cls.model_validate(loop)


class CronResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verb: str
    loops: list[CronLoop] = Field(default_factory=list)
    message: str
    cleared_count: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )


def _loop_origin(request_anchor: str | None) -> LoopOrigin:
    """The agent wrote the prompt, so its fires are judged against the request
    in force when it scheduled them, a user's ``/loop`` words included: the
    loop names that message by its id.
    """
    return LoopOrigin(created_by="agent", request_anchor=request_anchor)


async def run_cron(
    args: CronArgs,
    *,
    scheduled_loops: UnifiedScheduledLoops,
    request_anchor: str | None = None,
) -> CronResult:
    action = args.root
    match action.action:
        case "schedule":
            loop = await scheduled_loops.create_schedule(
                loop_schedule(action.interval_seconds, None),
                action.prompt,
                origin=_loop_origin(request_anchor),
            )
            return CronResult(
                verb="Scheduled",
                loops=[CronLoop.of(loop)],
                message=f"Scheduled loop {loop.id}",
            )
        case "schedule_cron":
            loop = await scheduled_loops.create_schedule(
                loop_schedule(None, action.cron),
                action.prompt,
                origin=_loop_origin(request_anchor),
            )
            return CronResult(
                verb="Scheduled",
                loops=[CronLoop.of(loop)],
                message=f"Scheduled loop {loop.id}",
            )
        case "update":
            try:
                loop = await scheduled_loops.update(
                    action.id,
                    action.prompt,
                    schedule=action.schedule,
                    expected_prompt=action.expected_prompt,
                    expected_schedule=action.expected_schedule,
                    origin=_loop_origin(request_anchor),
                )
            except ScheduledLoopConflictError as exc:
                raise LoopError(
                    f"Loop {action.id} changed since you listed it. List the "
                    "loops again, then retry the update with the prompt, "
                    "interval_seconds and cron the list returns."
                ) from exc
            return CronResult(
                verb="Updated",
                loops=[CronLoop.of(loop)],
                message=f"Updated loop {loop.id}",
            )
        case "list":
            loops = await scheduled_loops.list()
            return CronResult(
                verb="Listed",
                loops=[CronLoop.of(loop) for loop in loops],
                message=f"Listed {len(loops)} scheduled loops",
            )
        case "cancel":
            loop = await scheduled_loops.delete(action.id)
            return CronResult(
                verb="Cancelled",
                loops=[CronLoop.of(loop)],
                message=f"Cancelled loop {loop.id}",
            )
        case "clear":
            count = await scheduled_loops.clear()
            return CronResult(
                verb="Cleared",
                message=f"Cleared {count} scheduled loops",
                cleared_count=count,
            )


__all__ = [
    "CRON_TOOL_DESCRIPTION",
    "CRON_TOOL_NAME",
    "CronArgs",
    "CronLoop",
    "CronResult",
    "action_input_schema",
    "cron_input_schema",
    "cron_operation",
    "run_cron",
]
