"""The ``start_session`` tool: the attached client creates the session."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
import re
import time
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol
import uuid

from pydantic import BaseModel, ConfigDict, Field

from vibe.app_server.protocol import (
    SESSION_LIMIT_DEPTH,
    SESSION_LIMIT_STARTED_SESSIONS,
    SessionLimitRefusal,
    SessionSpawnCheckout,
    SessionSpawnNewWorktree,
    SessionSpawnParams,
    SessionSpawnResponse,
)
from vibe.config_values import THINKING_LEVELS, ThinkingLevel
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from vibe.core.agents.manager import AgentManager
    from vibe.core.config.vibe_schema import VibeConfigSchema
    from vibe.core.platform_auth import PlatformCredentialFactory

START_SESSION_TOOL_NAME = "start_session"

# Runaway backstops, high enough that normal use never reaches them. Only a
# session the user started may start sessions.
MAX_TURN_STARTED_SESSIONS: Final = 32
# Session messages and starts in a row with no user message between them.
MAX_SESSION_HOPS: Final = 32
# Past `MAX_SESSION_HOPS`, a send or start waits until this long after the
# message that put its turn there arrived, as a scheduled loop does.
HOP_PACE_SECONDS: Final = 30.0


class HopPacer:
    """Paces the sends and starts of a session whose chain is at the hop cap."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        seconds: float = HOP_PACE_SECONDS,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._seconds = seconds
        self._saturated_at: float | None = None
        self._released = asyncio.Event()
        self._generation = 0

    def arrived(self, hops: int) -> None:
        """A message, or a task, started the session's turn with ``hops``. A
        turn the user starts clears the pace and releases whatever waits on it. A
        capped arrival only restamps the deadline, so a failed start cannot
        release the waiters; a capped turn replacing a running one extends them
        to its own deadline.
        """
        if hops >= MAX_SESSION_HOPS:
            self._saturated_at = self._clock()
            return
        self._saturated_at = None
        self._generation += 1
        released, self._released = self._released, asyncio.Event()
        released.set()

    def joined(self, hops: int) -> None:
        """A message joined the running turn: its deadline stays the first
        one's, whatever arrives after.
        """
        if hops >= MAX_SESSION_HOPS and self._saturated_at is None:
            self._saturated_at = self._clock()

    @property
    def saturated_at(self) -> float | None:
        return self._saturated_at

    @saturated_at.setter
    def saturated_at(self, value: float | None) -> None:
        self._saturated_at = value

    async def wait(self) -> None:
        generation = self._generation
        while (
            self._generation == generation
            and (saturated_at := self._saturated_at) is not None
        ):
            remaining = saturated_at + self._seconds - self._clock()
            if remaining <= 0:
                return
            sleeping = asyncio.ensure_future(self._sleep(remaining))
            released = asyncio.ensure_future(self._released.wait())
            try:
                await asyncio.wait(
                    {sleeping, released}, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                sleeping.cancel()
                released.cancel()
            if sleeping.done() and not sleeping.cancelled():
                sleeping.result()


START_SESSION_TOOL_DESCRIPTION = f"""\
Start a separate coding session that works on a task on its own, next to this \
one. Use it when the user asks for something to be done in another session, \
for a side task that should not interrupt the current work, or for each \
independent part of a larger task (see Orchestration). The new session \
starts with `prompt` as its first message and knows nothing else, so the \
prompt must carry everything it needs: the goal, the \
relevant files, and what done looks like. Write it as the task itself, addressed \
to the session that will do it: it must not ask that session to start or use \
another session. It runs in the same project; choose `placement` 'new_worktree' \
when it will edit files this session is also working on, and 'current_checkout' \
when it should see this session's uncommitted changes. Choose `link` \
'attached' when the user asks for a sub-session, or the work is a piece of \
this session's task, and 'detached' when the user asks for a new session, or \
the work is unrelated and should outlive this one; when it is unclear which \
the user wants, ask them (with `ask_user_question` when you have it) before \
starting the session. Set `title` only when \
the user names the session: left out, the session names itself from its work. \
It runs like this one, on the same model, thinking level and approval policy; \
set `model` or `reasoning_effort` only when the user asks for one. When you \
tell the user, link the new session as in the result's `message`; do not \
quote its id. A subagent, and a session attached to another session, cannot start \
sessions, and one turn starts at most {MAX_TURN_STARTED_SESSIONS} sessions: past \
that, do the work here. After {MAX_SESSION_HOPS} messages and starts between \
sessions in a row without the user writing, this call blocks until \
{HOP_PACE_SECONDS:g} seconds after the message that started this turn arrived \
(time spent working counts), then goes through: just wait for it."""

ORCHESTRATION_INSTRUCTIONS = """\
## Orchestration

When a task, or a plan agreed with the user, splits into independent parts \
that each need their own branch, pull request or testing, start one attached \
session per part with `start_session` and coordinate them from here rather \
than doing the parts yourself; a session attached to another session, or a \
subagent, does its part itself. A single coherent change, small edits, questions, searches and \
reviews stay in this session, with `tools.agents` children when you have them."""

SPAWN_TIMEOUT_SECONDS = 120.0

_IDEMPOTENCY_NAMESPACE: Final = uuid.UUID("5b0f3c7e-6a1d-4f4e-9c55-2d8f0e7a4b61")


class StartSessionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(
        min_length=1,
        description=(
            "The new session's first message: the task itself, self-contained, "
            "written to the session that will do it."
        ),
    )
    title: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The session's name, only when the user gives one; otherwise the "
            "session names itself."
        ),
    )
    placement: Literal["current_checkout", "new_worktree"] = Field(
        description=(
            "'new_worktree' to work in a fresh worktree of the project, or "
            "'current_checkout' to work in this session's checkout."
        )
    )
    link: Literal["attached", "detached"] = Field(
        description=(
            "'attached' for a sub-task of this session's own work: it nests "
            "under this session, is archived with it and reports back here when "
            "done. 'detached' for separate work that lives on its own: a "
            "top-level session, not archived with this one, whose final "
            "message does not come back here."
        )
    )
    # Their descriptions list the host's models: see `start_session_input_schema`.
    model: str | None = Field(default=None, min_length=1)
    reasoning_effort: ThinkingLevel | None = None


@dataclass(frozen=True, slots=True)
class SpawnModel:
    alias: str
    display_name: str | None
    levels: tuple[ThinkingLevel, ...]


def spawn_models(
    config: VibeConfigSchema, *, credentials: PlatformCredentialFactory | None = None
) -> tuple[SpawnModel, ...]:
    from vibe.app_server._projection import offered_levels

    return tuple(
        SpawnModel(
            alias=model.alias,
            display_name=model.display_name,
            levels=tuple(offered_levels(config, model, credentials=credentials)),
        )
        for model in config.runnable_models().values()
    )


def start_session_input_schema(models: Sequence[SpawnModel]) -> dict[str, Any]:
    """Models are named in descriptions rather than an enum, so a user's
    "glm" can be matched to its alias, and the app-server checks the pick.
    """
    schema = StartSessionArgs.model_json_schema()
    properties: dict[str, Any] = schema["properties"]
    offered = "; ".join(
        f"{model.alias} ({model.display_name})"
        if model.display_name and model.display_name != model.alias
        else model.alias
        for model in models
    )
    properties["model"]["description"] = (
        "The alias of the model to run on, only when the user asks for one: "
        f"{offered}. Left out, it runs on this session's model."
    )
    levels = "; ".join(
        f"{model.alias}: {', '.join(model.levels)}" for model in models if model.levels
    )
    # The standard levels, then any level of a model's own its config lists.
    offered_levels = dict.fromkeys((
        *THINKING_LEVELS,
        *(level for model in models for level in model.levels),
    ))
    properties["reasoning_effort"] = {
        "anyOf": [{"type": "string", "enum": list(offered_levels)}, {"type": "null"}],
        "default": None,
        "description": (
            "How hard the model thinks, only when the user asks, among the levels "
            f"its model offers ({levels}). Left out, it thinks like this session, "
            "or at its model's default level on another model."
        ),
    }
    schema.pop("$defs", None)
    return schema


@dataclass(frozen=True, slots=True)
class SessionSettings:
    """What a session runs on, which a session it starts inherits."""

    model: str
    # None when the config leaves it unset: the child session then starts on
    # its model's default level.
    reasoning_effort: ThinkingLevel | None
    approval_policy: str
    agent: str | None = None


def session_settings(config: VibeConfigSchema, agents: AgentManager) -> SessionSettings:
    model = config.get_active_model()
    from vibe.core.agents.models import BuiltinAgentName

    agent = agents.active_agent.name
    return SessionSettings(
        model=model.alias,
        reasoning_effort=model.thinking if model.thinking_is_set else None,
        approval_policy=agents.active_policy.name,
        agent=None if agent == BuiltinAgentName.DEFAULT else agent,
    )


@dataclass(frozen=True, slots=True)
class SessionSpawnOrigin:
    checkout: SessionSpawnCheckout
    settings: SessionSettings
    models: tuple[SpawnModel, ...] = ()
    # Other names that pick one of ``models``, mapped to its alias: a name the
    # model catalog renamed.
    model_names: Mapping[str, str] = field(default_factory=dict)
    # Session messages and starts that led to the running turn since a user
    # wrote.
    hops: int = 0
    started_by: str | None = None
    subagent: bool = False
    # Sessions the running turn started; `count_turn_start` adds to it.
    turn_starts: int = 0
    count_turn_start: Callable[[int], None] = lambda _delta: None
    # Saves a started session's client id with the caller, so it lists the
    # session before the process running it saves anything.
    remember_started: Callable[[str], Awaitable[None]] | None = None
    # Notes an attached session, whose report the caller can wait for.
    report_owed: Callable[[str], None] | None = None
    # Waits out the hop pacing of the running turn's chain.
    pace_hops: Callable[[], Awaitable[None]] | None = None


class StartSessionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str
    title: str | None
    url: str | None
    message: str


class SessionSpawnError(Exception):
    def __init__(
        self, message: str, *, reason: SessionLimitRefusal | None = None
    ) -> None:
        super().__init__(message)
        self.reason = reason


type SessionOriginResolver = Callable[[str], SessionSpawnOrigin]


class SessionSpawner(Protocol):
    async def spawn_session(
        self, params: SessionSpawnParams
    ) -> SessionSpawnResponse: ...


async def run_start_session(
    args: StartSessionArgs,
    *,
    parent_session_id: str,
    invocation_id: str,
    origin_of: SessionOriginResolver,
    spawner: SessionSpawner,
) -> StartSessionResult:
    """The idempotency key only absorbs a repeated delivery of this one call.
    Recovery never re-runs an interrupted provided tool call (it fails it), and
    a model retry is a new call with a new key.
    """
    origin = origin_of(parent_session_id)
    if origin.subagent:
        raise SessionSpawnError(
            "A subagent cannot start sessions. Do the task here, or tell the "
            "main agent what should run in a session of its own.",
            reason=SESSION_LIMIT_DEPTH,
        )
    if origin.started_by is not None:
        raise SessionSpawnError(
            "Another session started this one, so it cannot start sessions. Do "
            "the task here, or tell the user what should run separately.",
            reason=SESSION_LIMIT_DEPTH,
        )
    if origin.turn_starts >= MAX_TURN_STARTED_SESSIONS:
        raise SessionSpawnError(
            f"This turn already started {MAX_TURN_STARTED_SESSIONS} sessions, "
            "the most one turn may. Do the rest of the work here, or tell the "
            "user.",
            reason=SESSION_LIMIT_STARTED_SESSIONS,
        )
    # The settings are those of the call; the hops and checkout are read again
    # once the pace has passed.
    inherited = origin.settings
    model, reasoning_effort = _model_choice(args, origin)
    idempotency_key = str(
        uuid.uuid5(_IDEMPOTENCY_NAMESPACE, f"{parent_session_id}/{invocation_id}")
    )
    # Counted before the client answers, so starts made at once see each other.
    origin.count_turn_start(1)
    try:
        if origin.hops >= MAX_SESSION_HOPS and origin.pace_hops is not None:
            await origin.pace_hops()
            origin = origin_of(parent_session_id)
        params = SessionSpawnParams(
            parent_session_id=parent_session_id,
            prompt=args.prompt,
            title=args.title,
            checkout=(
                SessionSpawnNewWorktree()
                if args.placement == "new_worktree"
                else origin.checkout
            ),
            idempotency_key=idempotency_key,
            model=model,
            reasoning_effort=reasoning_effort,
            approval_policy=inherited.approval_policy,
            agent=inherited.agent,
            hops=min(origin.hops + 1, MAX_SESSION_HOPS),
            attached=args.link == "attached",
        )
        async with asyncio.timeout(SPAWN_TIMEOUT_SECONDS):
            spawned = await spawner.spawn_session(params)
    except TimeoutError as exc:
        # The client keeps going after this, so the session may well exist.
        raise SessionSpawnError(
            f"The client did not confirm the session within "
            f"{SPAWN_TIMEOUT_SECONDS:g} seconds, so it may or may not have "
            "started. Do not start it again before the user has checked their "
            "sessions."
        ) from exc
    except BaseException:
        # Refused, so no session exists; a timeout above keeps the slot.
        origin.count_turn_start(-1)
        raise
    title = spawned.title or args.title
    # The server's id is the one its peer tools take.
    session_id = spawned.session_id
    # Before the save: the report can arrive while it runs.
    if params.attached and origin.report_owed is not None:
        origin.report_owed(session_id)
    if origin.remember_started is not None:
        try:
            await origin.remember_started(session_id)
        except Exception:
            # It started: a refusal now would make the model start it again.
            logger.warning("Could not save a started session", exc_info=True)
    return StartSessionResult(
        session_id=session_id,
        title=title,
        url=spawned.url,
        message=_started_message(title, spawned.url, attached=params.attached),
    )


def _model_choice(
    args: StartSessionArgs, origin: SessionSpawnOrigin
) -> tuple[str, ThinkingLevel | None]:
    """A level belongs to its model: on another model, the parent's may not be
    offered, so that model's default applies.
    """
    inherited = origin.settings
    picked = (
        origin.model_names.get(args.model, args.model)
        if args.model is not None
        else None
    )
    model = picked or inherited.model
    offered = {candidate.alias: candidate for candidate in origin.models}
    if picked is not None and picked not in offered:
        raise SessionSpawnError(
            f"There is no model {args.model!r}. Pick one of: {', '.join(offered)}."
        )
    level = args.reasoning_effort
    if level is None:
        return model, inherited.reasoning_effort if model == inherited.model else None
    levels = offered[model].levels if model in offered else ()
    if levels and level not in levels:
        raise SessionSpawnError(
            f"{model} does not offer {level!r} thinking. Pick one of: "
            f"{', '.join(levels)}."
        )
    return model, level


def _started_message(title: str | None, url: str | None, *, attached: bool) -> str:
    started = _started_label(title, url)
    if attached:
        return started
    return (
        f"{started}. It is a session of its own: its final message will not "
        "come back here."
    )


def _started_label(title: str | None, url: str | None) -> str:
    if url is None:
        return f'Started "{title}"' if title else "Started a new session"
    label = _escape_link_label(title) if title else "the new session"
    return f"Started [{label}]({url})"


def _escape_link_label(label: str) -> str:
    """A bracket in a title would otherwise end the link early."""
    return re.sub(r"([\\\[\]])", r"\\\1", label)


__all__ = [
    "HOP_PACE_SECONDS",
    "MAX_SESSION_HOPS",
    "MAX_TURN_STARTED_SESSIONS",
    "ORCHESTRATION_INSTRUCTIONS",
    "SPAWN_TIMEOUT_SECONDS",
    "START_SESSION_TOOL_DESCRIPTION",
    "START_SESSION_TOOL_NAME",
    "HopPacer",
    "SessionOriginResolver",
    "SessionSettings",
    "SessionSpawnError",
    "SessionSpawnOrigin",
    "SessionSpawner",
    "SpawnModel",
    "StartSessionArgs",
    "StartSessionResult",
    "run_start_session",
    "session_settings",
    "spawn_models",
    "start_session_input_schema",
]
