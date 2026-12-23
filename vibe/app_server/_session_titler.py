"""Give each open root Session a title, from what its Session follower hears.

One ``SessionTitler`` per open root Session consumes the Session's follower: it
counts model steps and Turn ends with ``TitleCadence``, and when a title call
is due it reads the public history, asks the title model through
``generate_session_title``, and hands the title to its ``commit`` function.
The commit runs under the Session's title lock, so a rename always wins: it
stops the titler first, and a reply that arrives after a rename is dropped.

The titler runs one call at a time. A rename stops it for good; a rewind
lets a running call finish, drops its result and recounts the steps from the
history that remains; closing the Session cancels the model call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
import os
from typing import TYPE_CHECKING, Protocol

from vibe.app_server._session_follower import EndedTurn, SessionFollowerConsumer
from vibe.app_server._session_titles import (
    DEFAULT_TITLE_POLICY,
    TitleCadence,
    TitleCompletion,
    TitlePolicy,
    TitleRequest,
    generate_session_title,
)
from vibe.app_server.models import PublicHistoryEntry
from vibe.core.config import UtilityFeature
from vibe.core.llm.utility_completion import run_utility_completion
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from vibe.app_server._session_api_commands import RequestTransport
    from vibe.config_values import ThinkingLevel
    from vibe.core.config import ModelConfig, ProviderConfig, VibeConfigSchema
    from vibe.core.llm.completion import UtilityCompletionBackend
    from vibe.core.llm.utility_credentials import UtilityCredentials
    from vibe.core.telemetry.send import TelemetryClient
    from vibe.core.telemetry.types import LaunchContext

# Only interactive clients show titles: the terminal, Desktop, VS Code, and
# ACP editor surfaces, whose sessions lists render them.
_TITLED_ENTRYPOINTS = frozenset({"cli", "desktop", "acp", "vscode"})
_DISABLE_ENV_VAR = "VIBE_TEST_DISABLE_AUTO_TITLE"


def auto_titles_enabled(config: VibeConfigSchema, entrypoint: str) -> bool:
    """Whether a root Session opened by ``entrypoint`` gets generated titles.

    ``VIBE_TEST_DISABLE_AUTO_TITLE=1`` turns them off, for harnesses that run
    the real CLI against a mock model.
    """
    if os.environ.get(_DISABLE_ENV_VAR) == "1":
        return False
    return config.session_logging.generate_titles and entrypoint in _TITLED_ENTRYPOINTS


def title_model(
    config: VibeConfigSchema,
) -> tuple[ModelConfig, ProviderConfig, ThinkingLevel | None]:
    """The model a title call runs on, its provider, and the thinking it asks.

    ``[utility_models].title``, else the active model: never the fast-model
    default, so titles read as they always have. Thinking is turned off when
    the model offers "off"; otherwise None keeps the model's own level.
    """
    model = config.get_utility_model(UtilityFeature.TITLE) or config.get_active_model()
    provider = config.get_provider_for_model(model)
    thinking: ThinkingLevel | None = "off" if "off" in model.thinking_levels else None
    return model, provider, thinking


def title_completion(
    *,
    config: Callable[[], VibeConfigSchema],
    session_id: str,
    credentials: Callable[[], UtilityCredentials | None],
    telemetry: TelemetryClient | None,
    launch_context: Callable[[], LaunchContext | None],
    http_transport_pool: object | None = None,
    completion_backend: UtilityCompletionBackend | None = None,
) -> TitleCompletion:
    """The title call of one Session, through ``run_utility_completion``.

    It reads the config and the credentials at each call, so a changed title
    model or prompt, or a move to another project, applies to the next title.
    The call samples at the model's own temperature and emits
    ``vibe.request_sent`` with call type ``title_generation`` through the
    Session's telemetry client. Its total time limit is
    ``generate_session_title``'s.
    """

    async def complete(request: TitleRequest) -> str | None:
        current = config()
        model, provider, thinking = title_model(current)
        return await run_utility_completion(
            config=current,
            system_prompt=current.title_prompt,
            user_content=request.user_content,
            max_tokens=request.max_tokens,
            request_timeout_seconds=request.request_timeout_seconds,
            retry_budget_seconds=request.retry_budget_seconds,
            feature=UtilityFeature.TITLE,
            launch_context=launch_context(),
            session_id=session_id,
            telemetry=telemetry,
            credentials=credentials(),
            fixed_model=(model, provider),
            use_model_temperature=True,
            thinking=thinking,
            http_transport_pool=http_transport_pool,
            completion_backend=completion_backend,
        )

    return complete


class TitleWriter(Protocol):
    """Writes a generated title through the runtime the Session runs on."""

    async def __call__(self, title: str) -> None: ...


def catalog_title_writer(transport: RequestTransport, session_id: str) -> TitleWriter:
    """The writer of a Session another runtime serves: ``catalog/rename``.

    A local Session is renamed through its Host instead, as the local
    transport does not serve the catalog.
    """
    from vibe.app_server._session_api_commands import rename_session

    async def write(title: str) -> None:
        await rename_session(transport, session_id, title)

    return write


# The Session's current title, as its runtime holds it.
type TitleReader = Callable[[], Awaitable[str | None]]
# The Session's whole public history.
type HistoryReader = Callable[[], Awaitable[Sequence[PublicHistoryEntry]]]
# Writes ``title`` if, under the Session's title lock, the titler still runs,
# the title is still ``expected`` and the history generation is still the one
# the call read; returns whether it wrote.
type TitleCommit = Callable[[str, str | None, int], Awaitable[bool]]


class SessionTitler(SessionFollowerConsumer):
    """Titles one open root Session, fed by its Session follower.

    A title call is never cut short by what makes its result stale. A rename
    stops the titler, a rewind moves the Session's history generation on, and
    the call's commit, which checks both under the title lock, drops the
    result. Closing the Session cancels only the model call, never a commit,
    so a close neither waits for the model nor splits a title write.
    """

    def __init__(
        self,
        session_id: str,
        *,
        read_title: TitleReader,
        read_history: HistoryReader,
        history_generation: Callable[[], int],
        complete: TitleCompletion,
        commit: TitleCommit,
        enabled: Callable[[], bool],
        policy: TitlePolicy = DEFAULT_TITLE_POLICY,
        hides_user_text: Callable[[], bool] = lambda: False,
    ) -> None:
        self.session_id = session_id
        self._read_title = read_title
        self._read_history = read_history
        self._history_generation = history_generation
        self._complete = complete
        self._commit = commit
        self._enabled = enabled
        self._policy = policy
        # Read at each call: the Session's hooks follow a reload or a move.
        self._hides_user_text = hides_user_text
        self._cadence = TitleCadence(policy=policy)
        # The title as this titler knows it: read once it starts, then the one
        # it wrote. A rename stops the titler instead of updating it.
        self._title: str | None = None
        self._started = False
        self._stopped = False
        self._turn_end_pending = False
        self._recount_pending = False
        self._task: asyncio.Task[None] | None = None
        self._setup_task: asyncio.Task[None] | None = None
        # The running call's history read and model call: what a close cancels.
        self._call: asyncio.Future[str | None] | None = None
        # Between a rewind's start and its end: nothing is read, nothing starts.
        self._paused = False
        # A Turn end that started a call the rewind dropped: due again if the
        # rewind fails and leaves the history as it was.
        self._dropped_turn_end = False
        # Since a rewind that failed: a call it made stale, given back after
        # the rewind ended, still restores its Turn end.
        self._rewind_failed = False

    @property
    def stopped(self) -> bool:
        """Whether this titler writes no more titles: renamed or closed."""
        return self._stopped

    @property
    def generating(self) -> bool:
        """Whether a title call runs."""
        return self._task is not None and not self._task.done()

    def entry_reported(self, entry: PublicHistoryEntry) -> None:
        self._cadence.observe(entry)
        self._tick(turn_ended=False)

    def turn_ended(self, ended: EndedTurn) -> None:
        self._tick(turn_ended=True)

    def history_reset(self) -> None:
        """Entries were removed: recount the steps from the history that remains.

        A running call goes on; its commit drops a title read from the history
        before the reset. A read already in flight is restarted, so the
        recount reads the history as it is now.
        """
        setup, self._setup_task = self._setup_task, None
        if setup is not None:
            setup.cancel()
        self._recount_pending = True
        self._tick(turn_ended=False)

    def rewind_started(self) -> None:
        """A rewind is removing history entries: until it ends, the titler
        reads nothing and starts no call.

        A running call goes on; its commit drops a result the rewind made stale.
        """
        self._paused = True
        self._rewind_failed = False
        setup, self._setup_task = self._setup_task, None
        if setup is not None:
            setup.cancel()

    def rewind_ended(self, *, landed: bool) -> None:
        """The rewind landed or failed: recount from the history as it is now.

        A failed rewind left the history as it was, so the Turn end a dropped
        call started from is due again. It does not wait for the follower's
        history reset, which a failed rewind never sends; a reset that comes
        later only recounts once more.
        """
        self._paused = False
        self._rewind_failed = not landed
        if not landed:
            self._turn_end_pending = self._turn_end_pending or self._dropped_turn_end
        self._dropped_turn_end = False
        self.history_reset()

    def stop(self) -> None:
        """Write no more titles: the user chose one. A running call goes on,
        and its commit drops the result.
        """
        self._stopped = True
        setup, self._setup_task = self._setup_task, None
        if setup is not None:
            setup.cancel()

    async def close(self) -> None:
        """The Session closes: write no more titles, and end the running call.

        Only the reads and the model call are cancelled, so the close does not
        wait for the model; a commit underway finishes its two writes. The
        close waits for both tasks to end, so no read of the Session outlives
        it.
        """
        setup = self._setup_task
        self.stop()
        call = self._call
        if call is not None and not call.done():
            call.cancel()
        await _cancelled(setup)
        await _cancelled(self._task)

    def _tick(self, *, turn_ended: bool) -> None:
        if self._paused:
            self._turn_end_pending = self._turn_end_pending or turn_ended
            return
        if self._stopped or not self._enabled():
            # Entries are still counted: titles turned on later start from them.
            return
        if not self._started or self._recount_pending:
            self._turn_end_pending = self._turn_end_pending or turn_ended
            self._schedule_setup()
            return
        self._maybe_start(turn_ended=turn_ended)

    def _schedule_setup(self) -> None:
        if self._stopped or self._paused:
            return
        if self._setup_task is not None and not self._setup_task.done():
            return
        self._setup_task = asyncio.create_task(
            self._setup(), name=f"session-title-setup:{self.session_id}"
        )

    async def _setup(self) -> None:
        """Read what the cadence starts or restarts from.

        The title first: a Session that already has one this titler did not
        write is never titled again, so its history is never read.
        """
        try:
            if not self._started:
                self._title = await self._read_title()
                self._started = True
            if self._cadence.is_manual(self._title):
                self._recount_pending = False
                return
            entries = await self._read_history()
        except Exception:
            logger.warning(
                "Reading the Session for its title failed",
                extra={"session_id": self.session_id},
                exc_info=True,
            )
            return
        if self._recount_pending:
            self._recount_pending = False
            self._cadence.reset(entries)
        else:
            for entry in entries:
                self._cadence.observe(entry)
        turn_ended, self._turn_end_pending = self._turn_end_pending, False
        self._maybe_start(turn_ended=turn_ended)

    def _maybe_start(self, *, turn_ended: bool) -> None:
        if self._stopped or not self._enabled():
            return
        if self.generating or self._paused or self._recount_pending:
            # Counted once the call ends, the rewind ends or the recount runs.
            self._turn_end_pending = self._turn_end_pending or turn_ended
            return
        turn_ended = turn_ended or self._turn_end_pending
        self._turn_end_pending = False
        if not self._cadence.begin_if_due(
            current_title=self._title, turn_ended=turn_ended
        ):
            return
        # Read now, not when the task first runs: a rewind that starts before
        # then moves the generation on, and the call's result is dropped.
        task = asyncio.create_task(
            self._generate(
                turn_ended=turn_ended,
                started_title=self._title,
                generation=self._history_generation(),
            ),
            name=f"session-title:{self.session_id}",
        )
        task.add_done_callback(self._call_ended)
        self._task = task

    def _call_ended(self, task: asyncio.Task[None]) -> None:
        if self._task is task:
            self._task = None
        # The call kept the titler busy: a due point met meanwhile applies now.
        # A rewind under way, or a recount pending, ticks once it is done.
        if task.cancelled() or self._stopped or self._paused:
            return
        if self._recount_pending:
            return
        self._maybe_start(turn_ended=False)

    async def _generate(
        self, *, turn_ended: bool, started_title: str | None, generation: int
    ) -> None:
        if self._stopped:
            # Renamed or closed before the call began: a close must not wait
            # for a model call it could not cancel yet.
            return
        call = asyncio.ensure_future(self._title_for(started_title))
        self._call = call
        try:
            title = await call
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if call.cancelled() and (current is None or not current.cancelling()):
                return  # The Session closed.
            raise
        finally:
            self._call = None
        if self._stopped:
            return
        if self._history_generation() != generation:
            # Read from history a rewind removed, whether or not it gave a
            # title: that attempt never had its chance, so the due point it
            # started from applies again.
            self._give_back(turn_ended=turn_ended)
            return
        if title is None or title == started_title:
            # The model confirmed the title it was shown, or gave none.
            if title is not None:
                self._cadence.record(title=title)
            return
        try:
            wrote = await self._commit(title, started_title, generation)
            if not wrote and self._history_generation() != generation:
                self._give_back(turn_ended=turn_ended)
        except Exception:
            # A Session that closed meanwhile fails its reads: nothing to say.
            if not self._stopped:
                logger.warning(
                    "Session title generation failed",
                    extra={"session_id": self.session_id},
                    exc_info=True,
                )
            return
        if wrote:
            self._title = title
            self._cadence.record(title=title)

    def _give_back(self, *, turn_ended: bool) -> None:
        self._cadence.give_back()
        if self._paused:
            self._dropped_turn_end = self._dropped_turn_end or turn_ended
        elif self._rewind_failed:
            # The rewind already ended, and left the history as it was.
            self._turn_end_pending = self._turn_end_pending or turn_ended

    async def _title_for(self, started_title: str | None) -> str | None:
        """Read the history and ask the model; None when no title comes back."""
        try:
            entries = await self._read_history()
        except Exception:
            # A Session that closed meanwhile fails its reads: nothing to say.
            if not self._stopped:
                logger.warning(
                    "Reading the Session for its title failed",
                    extra={"session_id": self.session_id},
                    exc_info=True,
                )
            return None
        return await generate_session_title(
            entries,
            previous_title=started_title,
            complete=self._complete,
            policy=self._policy,
            include_user_text=not self._hides_user_text(),
        )


async def _cancelled(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    with suppress(asyncio.CancelledError):
        await task


__all__ = [
    "HistoryReader",
    "SessionTitler",
    "TitleCommit",
    "TitleReader",
    "TitleWriter",
    "auto_titles_enabled",
    "catalog_title_writer",
    "title_completion",
    "title_model",
]
