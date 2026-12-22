"""The worktree side of a session's lifecycle: where it starts, and what it leaves.

Three things a front end has to get right -- start in the right directory, say
that directory is occupied, reclaim the ones nobody is standing in -- written
once so that none of them is written twice.

Everything here is shaped by paths, not by a wire format. That is what lets the
app server's two session backends and the CLI share one lifecycle instead of
each carrying its own: a caller states what it wants in the vocabulary below and
translates its own request into it, rather than this module learning every
caller's request type.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
import time

from vibe.core.git.worktree import (
    ManagedWorktree,
    PendingSessionHold,
    PreparedWorktree,
    RefreshedBase,
    WorktreeCreationPhase,
    WorktreeCreationProgress,
    WorktreeError,
    WorktreeProgressCallback,
    WorktreeRepository,
)
from vibe.core.git.worktree.naming_model import (
    CompletionBackendInput,
    suggest_worktree_name,
)
from vibe.core.llm.utility_credentials import UtilityCredentialsFactory
from vibe.core.telemetry.types import LaunchContext
from vibe.core.trusted_folders import TrustedFoldersManager
from vibe.observability.logging import logger


@dataclass(frozen=True, slots=True)
class UseExistingWorktree:
    """Run in a worktree that is already linked to the project."""

    cwd: Path


@dataclass(frozen=True, slots=True)
class CreateNamedWorktree:
    """Raise a worktree under a name the caller has already chosen."""

    name: str
    branch: str | None = None
    branch_off_in_use: bool = False


@dataclass(frozen=True, slots=True)
class CreateWorktreeForPrompt:
    """Raise a worktree and let the naming model choose what to call it.

    A ``name`` the caller already has (the agent's, say) replaces the model.
    """

    prompt: str | None = None
    name: str | None = None


type WorktreeRequest = (
    UseExistingWorktree | CreateNamedWorktree | CreateWorktreeForPrompt
)


@dataclass(frozen=True, slots=True)
class ResolvedWorktree:
    """The directory a session will run in, and what raising it created.

    `prepared` is None for a worktree that was already there, which is also what
    makes it the record of what a failed start has to undo: nothing to undo when
    nothing was raised.
    """

    cwd: Path
    prepared: PreparedWorktree | None = None
    pending_hold: PendingSessionHold | None = None


class SessionWorktrees:
    """Every worktree question a session has to answer."""

    def __init__(
        self,
        launch_context_getter: Callable[[], LaunchContext | None] | None = None,
        *,
        naming_credentials: UtilityCredentialsFactory | None = None,
    ) -> None:
        # Read lazily: the client metadata only exists after the app-server
        # handshake, and naming runs on the session-start path.
        self._launch_context_getter = launch_context_getter
        # The connection's credentials for the naming call; None reads the key.
        self._naming_credentials = naming_credentials

    def _launch_context(self) -> LaunchContext | None:
        if self._launch_context_getter is None:
            return None
        return self._launch_context_getter()

    # -- where a session starts -------------------------------------------

    @staticmethod
    def resolve(
        request: WorktreeRequest,
        base_cwd: Path,
        suggested_name: str | None = None,
        on_progress: WorktreeProgressCallback | None = None,
        base: RefreshedBase | None = None,
        *,
        trust_store: TrustedFoldersManager | None = None,
        copy_on_write: bool = False,
    ) -> ResolvedWorktree:
        """Turn a request into the directory the session will run in."""
        base_cwd = base_cwd.expanduser().resolve()
        if not base_cwd.is_dir():
            raise WorktreeError(f"Local project path is not a directory: {base_cwd}")

        match request:
            case UseExistingWorktree(cwd=cwd):
                requested = cwd.expanduser().resolve()
                with WorktreeRepository.open(
                    base_cwd, trust_store=trust_store
                ) as repository:
                    linked = repository.linked()
                if not any(worktree.path == requested for worktree in linked):
                    raise WorktreeError(
                        f"Worktree is not linked to the local project: {requested}"
                    )
                managed = ManagedWorktree.at(requested)
                pending_hold = (
                    None if managed is None else managed.hold_for_attachment()
                )
                if (
                    managed is not None
                    and pending_hold is None
                    and not requested.is_dir()
                ):
                    raise WorktreeError(f"Worktree is no longer available: {requested}")
                return ResolvedWorktree(cwd=requested, pending_hold=pending_hold)
            case CreateNamedWorktree(
                name=name, branch=branch, branch_off_in_use=branch_off
            ):
                with WorktreeRepository.open(
                    base_cwd, trust_store=trust_store, copy_on_write=copy_on_write
                ) as repository:
                    created = repository.prepare(
                        name,
                        branch=branch,
                        on_progress=on_progress,
                        base=base,
                        branch_in_use="branch_off" if branch_off else "fail",
                    )
            case CreateWorktreeForPrompt(prompt=prompt):
                with WorktreeRepository.open(
                    base_cwd, trust_store=trust_store, copy_on_write=copy_on_write
                ) as repository:
                    created = repository.prepare_auto(
                        prompt=prompt,
                        suggested_name=suggested_name,
                        on_progress=on_progress,
                        base=base,
                    )
        return ResolvedWorktree(
            cwd=created.path, prepared=created, pending_hold=created.pending_hold
        )

    async def resolve_for_start(
        self,
        request: WorktreeRequest,
        base_cwd: Path,
        on_progress: WorktreeProgressCallback | None = None,
        *,
        trust_store: TrustedFoldersManager | None = None,
        copy_on_write: bool = False,
        completion_backend: CompletionBackendInput = None,
    ) -> ResolvedWorktree:
        """Resolve off the event loop, cleaning up if the start is cancelled.

        Shielded because a cancellation between `git worktree add` returning and
        this coroutine resuming would leave a directory nobody knows about. The
        shield lets the creation finish so there is something to clean up, and
        the caller then cleans it up before re-raising.
        """
        started = time.monotonic()
        # Neither waits on the other: the name only decides the directory and
        # the branch, and the fetch only decides where that branch starts.
        (suggested_name, naming_ms), (base, base_ref_ms) = await asyncio.gather(
            _timed(
                lambda: self._suggest_name(
                    request,
                    base_cwd,
                    on_progress,
                    completion_backend=completion_backend,
                )
            ),
            _timed(
                lambda: self._refresh_base(
                    request, base_cwd, on_progress, trust_store=trust_store
                )
            ),
        )
        prepared_at = time.monotonic()
        resolve = asyncio.create_task(
            asyncio.to_thread(
                self.resolve,
                request,
                base_cwd,
                suggested_name,
                on_progress,
                base,
                trust_store=trust_store,
                copy_on_write=copy_on_write,
            )
        )
        try:
            resolved = await asyncio.shield(resolve)
        except asyncio.CancelledError:
            with suppress(BaseException):
                resolved = await resolve
                await self.cleanup(resolved.prepared, resolved.pending_hold)
            raise
        logger.info(
            "Worktree resolved for session start request=%s total_ms=%d "
            "naming_ms=%d base_ref_ms=%d resolve_ms=%d",
            type(request).__name__,
            (time.monotonic() - started) * 1000,
            naming_ms,
            base_ref_ms,
            (time.monotonic() - prepared_at) * 1000,
        )
        return resolved

    async def resolve_fork(
        self,
        base_cwd: Path,
        *,
        trust_store: TrustedFoldersManager | None = None,
        copy_on_write: bool = False,
    ) -> ResolvedWorktree:
        """Create an independent checkout when the source is Vibe-managed.

        An ordinary directory is retained unchanged. Vibe has no ownership
        record for it, so creating and later reaping a derived checkout would
        exceed the lifecycle this class can safely manage.
        """
        base_cwd = base_cwd.expanduser().resolve()
        managed = ManagedWorktree.at(base_cwd)
        if managed is None:
            return ResolvedWorktree(cwd=base_cwd)

        acquire_hold = asyncio.create_task(
            asyncio.to_thread(managed.hold_for_attachment)
        )
        try:
            source_hold = await asyncio.shield(acquire_hold)
        except asyncio.CancelledError:
            with suppress(BaseException):
                source_hold = await acquire_hold
                if source_hold is not None:
                    source_hold.release()
            raise
        if source_hold is None:
            raise WorktreeError(
                f"Managed source worktree is no longer available: {base_cwd}"
            )

        resolve = asyncio.create_task(
            asyncio.to_thread(
                self._resolve_fork,
                base_cwd,
                suggested_name=f"{managed.name}-fork",
                trust_store=trust_store,
                copy_on_write=copy_on_write,
            )
        )
        try:
            return await asyncio.shield(resolve)
        except asyncio.CancelledError:
            with suppress(BaseException):
                resolved = await resolve
                await self.cleanup(resolved.prepared, resolved.pending_hold)
            raise
        finally:
            source_hold.release()

    @staticmethod
    def _resolve_fork(
        base_cwd: Path,
        *,
        suggested_name: str,
        trust_store: TrustedFoldersManager | None = None,
        copy_on_write: bool = False,
    ) -> ResolvedWorktree:
        with WorktreeRepository.open(
            base_cwd, trust_store=trust_store, copy_on_write=copy_on_write
        ) as repository:
            created = repository.prepare_fork(suggested_name=suggested_name)
        return ResolvedWorktree(
            cwd=created.path, prepared=created, pending_hold=created.pending_hold
        )

    @staticmethod
    async def _refresh_base(
        request: WorktreeRequest,
        base_cwd: Path,
        on_progress: WorktreeProgressCallback | None = None,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> RefreshedBase | None:
        """Fetch where the new branch starts, alongside the model naming it.

        Only the prompt arm, the one that waits on a model: a named request may
        reuse a branch that has no use for the fetch, and has nothing to overlap
        it with. None leaves the fetch to the creation.
        """
        if not isinstance(request, CreateWorktreeForPrompt):
            return None

        def refresh() -> RefreshedBase:
            with WorktreeRepository.open(
                base_cwd, trust_store=trust_store
            ) as repository:
                return repository.refresh_base(on_progress)

        return await asyncio.to_thread(refresh)

    async def _suggest_name(
        self,
        request: WorktreeRequest,
        base_cwd: Path,
        on_progress: WorktreeProgressCallback | None = None,
        *,
        completion_backend: CompletionBackendInput = None,
    ) -> str | None:
        """Ask the model for a name, before the resolve that runs in a thread.

        Only the prompt arm pays for the call: every other one was given a name
        by the caller, and waiting on a model to confirm one is latency for
        nothing.
        """
        if not isinstance(request, CreateWorktreeForPrompt):
            return None
        if request.name is not None:
            return request.name
        if request.prompt and on_progress is not None:
            on_progress(WorktreeCreationProgress(WorktreeCreationPhase.NAMING))
        return await suggest_worktree_name(
            request.prompt,
            cwd=base_cwd,
            launch_context=self._launch_context(),
            credentials=self._naming_credentials,
            completion_backend=completion_backend,
        )

    @staticmethod
    async def cleanup(
        worktree: PreparedWorktree | None,
        pending_hold: PendingSessionHold | None = None,
    ) -> None:
        """Undo what this start did, and only that.

        Takes what raising the worktree produced rather than the resolution it
        came in, because a resolution that raised nothing has nothing here to
        undo -- which is the same None a caller who never asked for one holds.

        Best effort throughout: the session has already failed, and a directory
        left behind is worth less than the error the caller is about to raise.
        """
        if pending_hold is not None:
            pending_hold.release()
        if worktree is None or not worktree.created:
            return
        try:
            await asyncio.to_thread(
                worktree.remove, delete_branch=worktree.branch_created
            )
        except Exception as exc:
            logger.warning(
                "Failed to clean up worktree after session startup failure",
                exc_info=exc,
            )
            return
        if managed := ManagedWorktree.at(worktree.root):
            managed.forget()

    @staticmethod
    async def restore(
        cwd: Path, *, trust_store: TrustedFoldersManager | None = None
    ) -> bool:
        managed = ManagedWorktree.at(cwd)
        if managed is None:
            return False
        return await asyncio.to_thread(managed.restore, cwd, trust_store=trust_store)

    # -- who is standing in it ---------------------------------------------

    @staticmethod
    def hold(
        cwd: Path,
        session_id: str,
        pending_hold: PendingSessionHold | None = None,
        session_dir: Path | None = None,
    ) -> None:
        """Mark the worktree a session is standing in as occupied.

        Retention pruning reads this marker before deleting a worktree. A session
        that never marks its own can lose its checkout. `at` answers None for a
        directory Vibe did not create, which is most of them, so this does
        nothing outside one. A session with a `session_dir` also joins the
        worktree, which is then reaped once every session that joined is
        archived or deleted.
        """
        if managed := ManagedWorktree.at(cwd):
            managed.hold(session_id, pending_hold, session_dir)
        elif pending_hold is not None:
            pending_hold.release()

    @staticmethod
    def root(cwd: Path) -> Path | None:
        """Which managed worktree a directory sits in, if any.

        None for a path outside every one, which compares unequal to any root
        and equal to another such path: two unmanaged directories share no hold
        to preserve, so a move between them takes and gives back nothing.
        """
        managed = ManagedWorktree.at(cwd)
        return None if managed is None else managed.root

    @staticmethod
    def release(cwd: Path, session_id: str) -> None:
        """Drop the mark on the way out, so the worktree can be reclaimed later.

        A marker that outlives its process keeps that worktree undeletable for
        good, so this runs before the slower parts of a close rather than after.
        """
        if managed := ManagedWorktree.at(cwd):
            managed.release_holder(session_id)


async def _timed[T](work: Callable[[], Awaitable[T]]) -> tuple[T, float]:
    started = time.monotonic()
    result = await work()
    return result, (time.monotonic() - started) * 1000
