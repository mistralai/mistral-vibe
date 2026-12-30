from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import suppress
from typing import Literal
from uuid import uuid4

from vibe.app_server._loop_schedule import ScheduledLoopSchedule
from vibe.app_server._model import validate_wire
from vibe.app_server._streaming import BoundedEventQueue, stream_until_complete
from vibe.app_server.client_state import ClientSessionState
from vibe.app_server.connection import AppServerResourceConnection
from vibe.app_server.events import (
    AppServerEvent,
    ClientProjection,
    HistoryEntryAdded,
    HistoryEntryUpdated,
)
from vibe.app_server.models import (
    ContentBlock,
    PreparedPrompt,
    PublicGoal,
    PublicHistoryEntry,
    PublicSession,
    PublicSessionState,
    ScheduledLoop,
    SessionLogSummary,
    WorkspaceTrustDecision,
)
from vibe.app_server.protocol import (
    EmptyResponse,
    GoalClearParams,
    GoalClearResponse,
    GoalGetParams,
    GoalGetResponse,
    GoalSetParams,
    GoalSetResponse,
    LoopsClearParams,
    LoopsClearResponse,
    LoopsCreateParams,
    LoopsCreateResponse,
    LoopsDeleteParams,
    LoopsDeleteResponse,
    LoopsListParams,
    LoopsListResponse,
    LoopsPreviewParams,
    LoopsPreviewResponse,
    LoopsUpdateParams,
    LoopsUpdateResponse,
    PageRequest,
    ReviewBaselineParams,
    ReviewBaselineResponse,
    ReviewHunksParams,
    ReviewHunksResponse,
    ReviewMutationParams,
    ReviewStateParams,
    ReviewStateResponse,
    ReviewTurnDiffParams,
    ReviewTurnDiffResponse,
    SessionCompactParams,
    SessionCompactResponse,
    SessionDeleteParams,
    SessionForkParams,
    SessionForkResponse,
    SessionHistoryClearParams,
    SessionHistoryClearResponse,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionListParams,
    SessionListResponse,
    SessionLogReadParams,
    SessionLogReadResponse,
    SessionReadParams,
    SessionReadResponse,
    SessionRelocateParams,
    SessionRelocateResponse,
    SessionResumeResponse,
    SessionRewindParams,
    SessionRewindReadParams,
    SessionRewindReadResponse,
    SessionRewindResponse,
    SessionRewindSummarizeParams,
    SessionRewindSummarizeResponse,
    SessionSettingsUpdateParams,
    SessionShellCommandParams,
    SessionShellCommandResponse,
    SessionTitleUpdateParams,
    SessionTitleUpdateResponse,
    WorkspacePromptPrepareParams,
    WorkspacePromptPrepareResponse,
    WorkspaceTrustDecisionParams,
    WorkspaceTrustStatusParams,
    WorkspaceTrustStatusResponse,
)
from vibe.app_server.review import ReviewOwner, ReviewTarget

type ShellTimelineEvent = HistoryEntryAdded | HistoryEntryUpdated


class ShellResource:
    def __init__(
        self, connection: AppServerResourceConnection, state: ClientSessionState
    ) -> None:
        self._connection = connection
        self._state = state
        self._events: dict[str, asyncio.Queue[ShellTimelineEvent]] = {}

    async def run(
        self, command: str, *, timeout_seconds: float | None = None
    ) -> AsyncGenerator[ShellTimelineEvent]:
        """Run a manual shell command and stream its effect entry.

        A command that ends while a turn is running still succeeds, but its
        output is not added to the model's context.
        """
        client = await self._connection.connect()
        operation_id = str(uuid4())
        events = BoundedEventQueue[ShellTimelineEvent]()
        self._events[operation_id] = events
        completed = False
        request = asyncio.create_task(
            client.request(
                "session/shellCommand",
                SessionShellCommandParams(
                    session_id=self._state.session_id,
                    command=command,
                    timeout_seconds=timeout_seconds,
                    operation_id=operation_id,
                    action="run",
                ),
                wait_for_incoming=True,
            )
        )
        try:
            async for event in stream_until_complete(events, request):
                yield event
            validate_wire(SessionShellCommandResponse, await request)
            completed = True
        finally:
            if not request.done():
                request.cancel()
                with suppress(asyncio.CancelledError):
                    await request
            try:
                if not completed:
                    with suppress(Exception):
                        validate_wire(
                            SessionShellCommandResponse,
                            await client.request(
                                "session/shellCommand",
                                SessionShellCommandParams(
                                    session_id=self._state.session_id,
                                    operation_id=operation_id,
                                    action="interrupt",
                                ),
                            ),
                        )
            finally:
                self._events.pop(operation_id, None)

    async def consume_event(self, event: AppServerEvent) -> bool:
        match event:
            case HistoryEntryAdded(entry=entry) | HistoryEntryUpdated(entry=entry):
                events = self._events.get(entry.id)
            case _:
                return False
        if events is None:
            return False
        await events.put(event)
        return True


class SessionResource:
    def __init__(
        self, connection: AppServerResourceConnection, state: ClientSessionState
    ) -> None:
        self._connection = connection
        self._state = state

    @property
    def id(self) -> str:
        return self._state.session_id

    @property
    def state(self) -> PublicSessionState:
        return self._state.state

    @property
    def history(self) -> list[PublicHistoryEntry]:
        return self._state.projection.history

    async def list(self, cwd: str | None = None) -> list[PublicSession]:
        client = await self._connection.connect()
        cursor: str | None = None
        sessions: list[PublicSession] = []
        while True:
            response = validate_wire(
                SessionListResponse,
                await client.request(
                    "session/list", SessionListParams(cwd=cwd, cursor=cursor)
                ),
            )
            sessions.extend(response.items)
            if response.next_cursor is None:
                break
            cursor = response.next_cursor
        return sessions

    @property
    def history_before_cursor(self) -> str | None:
        return self._state.projection.history_before_cursor

    async def delete(self, session_id: str) -> None:
        client = await self._connection.connect()
        validate_wire(
            EmptyResponse,
            await client.request(
                "session/delete", SessionDeleteParams(session_id=session_id)
            ),
        )

    async def rename(self, title: str) -> str:
        return (await self.rename_with_metadata(title)).title

    async def rename_with_metadata(self, title: str) -> SessionTitleUpdateResponse:
        client = await self._connection.connect()
        response = validate_wire(
            SessionTitleUpdateResponse,
            await client.request(
                "session/rename",
                SessionTitleUpdateParams(
                    session_id=self._state.session_id, title=title
                ),
            ),
        )
        self._state.session_log = self._state.session_log.model_copy(
            update={"title": response.title}
        )
        self._state.state.session.title = response.title
        return response

    async def read_log(self) -> SessionLogSummary:
        client = await self._connection.connect()
        response = validate_wire(
            SessionLogReadResponse,
            await client.request(
                "session/log/read",
                SessionLogReadParams(session_id=self._state.session_id),
            ),
        )
        self._state.session_log = response.log
        return response.log

    async def resume(
        self, session_id: str, *, on_adopt: Callable[[], None] | None = None
    ) -> None:
        client = await self._connection.connect()
        adopted: SessionResumeResponse | None = None

        def _adopt(raw_response: dict[str, object]) -> None:
            nonlocal adopted
            response = validate_wire(SessionResumeResponse, raw_response)
            self._state.projection = ClientProjection(response.state)
            self._state.reset_usage_baseline()
            self._connection.mark_session_attached()
            if on_adopt is not None:
                on_adopt()
            adopted = response

        await client.request(
            "session/resume",
            self._connection.resume_params(session_id),
            response_boundary=_adopt,
        )
        if adopted is None:
            raise RuntimeError("Session resume response was not adopted")

    async def get_session_history(
        self, session_id: str, history_limit: int = 200
    ) -> list[PublicHistoryEntry]:
        client = await self._connection.connect()
        response = validate_wire(
            SessionReadResponse,
            await client.request(
                "session/read",
                SessionReadParams(
                    session_id=session_id,
                    history=PageRequest(limit=history_limit),
                    turns=None,
                ),
            ),
        )
        return response.state.history or []

    async def update_settings(
        self, *, max_turns: int | None = None, max_tokens: int | None = None
    ) -> None:
        client = await self._connection.connect()
        validate_wire(
            EmptyResponse,
            await client.request(
                "session/settings/update",
                SessionSettingsUpdateParams(
                    session_id=self._state.session_id,
                    max_turns=max_turns,
                    max_tokens=max_tokens,
                ),
            ),
        )

    async def fork(
        self, entry_id: str | None = None, *, attach: bool = True
    ) -> SessionForkResponse:
        client = await self._connection.connect()
        response = validate_wire(
            SessionForkResponse,
            await client.request(
                "session/fork",
                SessionForkParams(
                    source_session_id=self._state.session_id,
                    entry_id=entry_id,
                    attach=attach,
                ),
            ),
        )
        if attach:
            self._state.projection.replace_state(response.state)
            self._state.reset_usage_baseline()
            self._connection.mark_session_attached()
        return response

    async def _fetch_history_page(
        self,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
        cursor: str | None = None,
        limit: int,
        sort_direction: Literal["forward", "backward"] = "backward",
    ) -> SessionHistoryListResponse:
        client = await self._connection.connect()
        response = validate_wire(
            SessionHistoryListResponse,
            await client.request(
                "session/history/list",
                SessionHistoryListParams(
                    session_id=session_id or self._state.session_id,
                    turn_id=turn_id,
                    page=PageRequest(
                        cursor=cursor, limit=limit, direction=sort_direction
                    ),
                ),
            ),
        )
        return response

    async def load_before(
        self, entry_id: str, limit: int = 10
    ) -> SessionHistoryListResponse:
        page = await self._fetch_history_page(
            cursor=entry_id, limit=limit, sort_direction="backward"
        )
        self._state.projection.prepend_history_page(page.items)
        self._state.state.history_before_cursor = page.next_cursor
        return page

    async def list_history(
        self,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
        before: str | None = None,
        after: str | None = None,
        limit: int = 200,
    ) -> SessionHistoryListResponse:
        return await self._fetch_history_page(
            session_id=session_id,
            turn_id=turn_id,
            cursor=before or after,
            limit=limit,
            sort_direction=(
                "forward" if after is not None and before is None else "backward"
            ),
        )

    async def clear_history(self) -> None:
        client = await self._connection.connect()
        response = validate_wire(
            SessionHistoryClearResponse,
            await client.request(
                "session/history/clear",
                SessionHistoryClearParams(session_id=self._state.session_id),
            ),
        )
        self._state.projection.replace_state(response.state)
        self._state.reset_usage_baseline()
        self._state.session_log = response.session_log
        self._connection.mark_session_attached()

    async def compact(self, extra_instructions: str = "") -> str:
        client = await self._connection.connect()
        response = validate_wire(
            SessionCompactResponse,
            await client.request(
                "session/compact",
                SessionCompactParams(
                    session_id=self._state.session_id,
                    extra_instructions=extra_instructions,
                ),
            ),
        )
        self._state.projection.replace_state(response.state)
        self._state.session_log = response.session_log
        self._connection.mark_session_attached()
        return response.summary

    async def rewind_has_file_changes(self, entry_id: str) -> bool:
        return bool(await self.rewind_preview(entry_id))

    async def rewind_preview(self, entry_id: str) -> list[str]:
        return (await self.rewind_read(entry_id)).paths

    async def rewind_read(self, entry_id: str) -> SessionRewindReadResponse:
        client = await self._connection.connect()
        return validate_wire(
            SessionRewindReadResponse,
            await client.request(
                "session/rewind/read",
                SessionRewindReadParams(
                    session_id=self._state.session_id, entry_id=entry_id
                ),
            ),
        )

    async def rewind(
        self,
        entry_id: str,
        *,
        restore_files: bool,
        inplace: bool = False,
        stop_background_processes: bool = False,
    ) -> SessionRewindResponse:
        client = await self._connection.connect()
        response = validate_wire(
            SessionRewindResponse,
            await client.request(
                "session/rewind",
                SessionRewindParams(
                    session_id=self._state.session_id,
                    entry_id=entry_id,
                    restore_files=restore_files,
                    inplace=inplace,
                    stop_background_processes=stop_background_processes,
                ),
            ),
        )
        self._state.projection.replace_state(response.state)
        self._state.session_log = response.session_log
        self._connection.mark_session_attached()
        return response

    async def summarize(
        self,
        entry_id: str,
        *,
        scope: Literal["from_here", "up_to_here"],
        extra_instructions: str = "",
        stop_background_processes: bool = False,
    ) -> SessionRewindSummarizeResponse:
        client = await self._connection.connect()
        response = validate_wire(
            SessionRewindSummarizeResponse,
            await client.request(
                "session/rewind/summarize",
                SessionRewindSummarizeParams(
                    session_id=self._state.session_id,
                    entry_id=entry_id,
                    scope=scope,
                    extra_instructions=extra_instructions,
                    stop_background_processes=stop_background_processes,
                ),
            ),
        )
        self._state.projection.replace_state(response.state)
        self._state.session_log = response.session_log
        self._connection.mark_session_attached()
        return response

    async def relocate(self, cwd: str) -> SessionRelocateResponse:
        client = await self._connection.connect()
        response = validate_wire(
            SessionRelocateResponse,
            await client.request(
                "session/relocate",
                SessionRelocateParams(session_id=self._state.session_id, cwd=cwd),
            ),
        )
        self._state.projection.replace_state(response.state)
        return response


class ReviewResource:
    def __init__(
        self, connection: AppServerResourceConnection, state: ClientSessionState
    ) -> None:
        self._connection = connection
        self._state = state

    async def state(self) -> ReviewStateResponse:
        client = await self._connection.connect()
        return validate_wire(
            ReviewStateResponse,
            await client.request(
                "review/state", ReviewStateParams(session_id=self._state.session_id)
            ),
        )

    async def baseline(self, path: str) -> ReviewBaselineResponse:
        client = await self._connection.connect()
        return validate_wire(
            ReviewBaselineResponse,
            await client.request(
                "review/baseline",
                ReviewBaselineParams(session_id=self._state.session_id, path=path),
            ),
        )

    async def turn_diff(self, path: str, owner: ReviewOwner) -> ReviewTurnDiffResponse:
        client = await self._connection.connect()
        return validate_wire(
            ReviewTurnDiffResponse,
            await client.request(
                "review/turnDiff",
                ReviewTurnDiffParams(
                    session_id=self._state.session_id, path=path, owner=owner
                ),
            ),
        )

    async def hunks(
        self, path: str, owner: ReviewOwner | None = None
    ) -> ReviewHunksResponse:
        client = await self._connection.connect()
        return validate_wire(
            ReviewHunksResponse,
            await client.request(
                "review/hunks",
                ReviewHunksParams(
                    session_id=self._state.session_id, path=path, owner=owner
                ),
            ),
        )

    async def approve(self, target: ReviewTarget) -> None:
        await self._mutate("review/approve", target)

    async def revert(self, target: ReviewTarget) -> None:
        await self._mutate("review/revert", target)

    async def _mutate(
        self, method: Literal["review/approve", "review/revert"], target: ReviewTarget
    ) -> None:
        client = await self._connection.connect()
        validate_wire(
            EmptyResponse,
            await client.request(
                method,
                ReviewMutationParams(session_id=self._state.session_id, target=target),
            ),
        )


class WorkspaceResource:
    def __init__(
        self, connection: AppServerResourceConnection, state: ClientSessionState
    ) -> None:
        self._connection = connection
        self._state = state

    async def prepare_prompt(
        self, message: str, *, title_content: list[ContentBlock] | None = None
    ) -> PreparedPrompt:
        client = await self._connection.connect()
        response = validate_wire(
            WorkspacePromptPrepareResponse,
            await client.request(
                "workspace/prompt/prepare",
                WorkspacePromptPrepareParams(
                    session_id=self._state.session_id,
                    message=message,
                    title_content=title_content,
                ),
            ),
        )
        return response.prompt

    async def trust_status(
        self, cwd: str | None = None
    ) -> WorkspaceTrustStatusResponse:
        client = await self._connection.connect()
        return validate_wire(
            WorkspaceTrustStatusResponse,
            await client.request(
                "workspace/trust/status",
                WorkspaceTrustStatusParams(cwd=cwd or self._state.state.session.cwd),
            ),
        )

    async def decide_trust(
        self, decision: WorkspaceTrustDecision, *, cwd: str | None = None
    ) -> WorkspaceTrustStatusResponse:
        client = await self._connection.connect()
        return validate_wire(
            WorkspaceTrustStatusResponse,
            await client.request(
                "workspace/trust/decision",
                WorkspaceTrustDecisionParams(
                    session_id=self._state.session_id, cwd=cwd, decision=decision
                ),
            ),
        )


class LoopsResource:
    def __init__(
        self, connection: AppServerResourceConnection, state: ClientSessionState
    ) -> None:
        self._connection = connection
        self._state = state

    async def preview(self, schedule: ScheduledLoopSchedule) -> float:
        client = await self._connection.connect()
        response = validate_wire(
            LoopsPreviewResponse,
            await client.request(
                "loops/preview", LoopsPreviewParams(schedule=schedule)
            ),
        )
        return response.next_fire_at

    async def list(self) -> list[ScheduledLoop]:
        client = await self._connection.connect()
        response = validate_wire(
            LoopsListResponse,
            await client.request(
                "loops/list", LoopsListParams(session_id=self._state.session_id)
            ),
        )
        return list(response.loops)

    async def create(
        self, interval: str | None, prompt: str, *, cron: str | None = None
    ) -> ScheduledLoop:
        client = await self._connection.connect()
        response = validate_wire(
            LoopsCreateResponse,
            await client.request(
                "loops/create",
                LoopsCreateParams(
                    session_id=self._state.session_id,
                    interval=interval,
                    cron=cron,
                    prompt=prompt,
                ),
            ),
        )
        return response.loop

    async def update(
        self,
        loop_id: str,
        prompt: str,
        *,
        schedule: ScheduledLoopSchedule,
        expected_prompt: str,
        expected_schedule: ScheduledLoopSchedule,
    ) -> ScheduledLoop:
        client = await self._connection.connect()
        response = validate_wire(
            LoopsUpdateResponse,
            await client.request(
                "loops/update",
                LoopsUpdateParams(
                    session_id=self._state.session_id,
                    loop_id=loop_id,
                    prompt=prompt,
                    schedule=schedule,
                    expected_prompt=expected_prompt,
                    expected_schedule=expected_schedule,
                ),
            ),
        )
        return response.loop

    async def delete(self, loop_id: str) -> ScheduledLoop:
        client = await self._connection.connect()
        response = validate_wire(
            LoopsDeleteResponse,
            await client.request(
                "loops/delete",
                LoopsDeleteParams(session_id=self._state.session_id, loop_id=loop_id),
            ),
        )
        return response.loop

    async def clear(self) -> int:
        client = await self._connection.connect()
        response = validate_wire(
            LoopsClearResponse,
            await client.request(
                "loops/clear", LoopsClearParams(session_id=self._state.session_id)
            ),
        )
        return response.count


class GoalResource:
    def __init__(
        self, connection: AppServerResourceConnection, state: ClientSessionState
    ) -> None:
        self._connection = connection
        self._state = state

    async def get(self) -> PublicGoal | None:
        client = await self._connection.connect()
        response = validate_wire(
            GoalGetResponse,
            await client.request(
                "goal/get", GoalGetParams(session_id=self._state.session_id)
            ),
        )
        return response.goal

    async def set(self, **fields: object) -> PublicGoal:
        """Send ``goal/set`` with only the given fields.

        An omitted ``token_budget`` keeps the budget, so the request carries only
        what the caller set: a full dump would send ``null`` and remove it.
        """
        params = GoalSetParams.model_validate({
            "session_id": self._state.session_id,
            **fields,
        })
        client = await self._connection.connect()
        response = validate_wire(
            GoalSetResponse,
            await client.request(
                "goal/set",
                params.model_dump(mode="json", by_alias=True, exclude_unset=True),
            ),
        )
        return response.goal

    async def clear(self, expected_goal_id: str) -> bool:
        client = await self._connection.connect()
        response = validate_wire(
            GoalClearResponse,
            await client.request(
                "goal/clear",
                GoalClearParams(
                    session_id=self._state.session_id, expected_goal_id=expected_goal_id
                ),
            ),
        )
        return response.cleared
