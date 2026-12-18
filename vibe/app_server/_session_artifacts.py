"""Session artifact lifecycle — creation, dedup, persistence.

Wraps ``vibe.core.session.artifact_detector`` for one session: inspects finished
shell effects, builds ``SessionArtifact`` models (mirroring the Vibe Code Web
contract), dedupes on a stable ``external_key``, and persists them into the
session's ``meta.json`` under ``SessionMetadata.artifacts``.

Persistence is best-effort: a corrupted ``meta.json`` must never break session
event processing — the in-memory artifact survives and the caller is still
notified.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
import dataclasses
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from giturlparse import parse as parse_git_url
from uuid_utils import uuid7

from vibe.app_server._dispatch import (
    DispatchResult,
    RequestFailure,
    method_not_found,
    validate_params,
)
from vibe.app_server._model import ProtocolModel
from vibe.app_server._pull_request_cache import (
    CachedPullRequest,
    PullRequestDetails,
    pull_request_cache,
    read_recently,
)
from vibe.app_server._session_data_store import SessionDataStore
from vibe.app_server.protocol import (
    ArtifactsListParams,
    ArtifactsListResponse,
    ArtifactsMarkViewedParams,
    EmptyResponse,
    ProtocolErrorCode,
    PublicChecksSummary,
    PublicCheckStatus,
    PublicGitHubPullRequestDetails,
    PublicGitLabMergeRequestDetails,
    PublicPullRequestArtifactDetails,
    PublicSessionArtifact,
    PublicWorktreeArtifact,
)
from vibe.core.git.errors import GitError
from vibe.core.git.forge_sync import (
    ChecksWireStatus,
    ForgeSyncError,
    GitHubPullRequestRef,
    GitHubRefusedError,
    ReviewWireDecision,
    derive_pr_status,
)
from vibe.core.git.remote import parse_github_url
from vibe.core.git.repo import GitRepo
from vibe.core.git.worktree.repository import WorktreeRepository
from vibe.core.session.artifact_detector import (
    DetectedPullRequest,
    cli_binary_source,
    extract_checked_out_prs,
    extract_draft_from_command,
    extract_pr_from_tool_result,
    extract_prs_from_output,
    find_cli_binary,
    is_pr_creation_command,
    pr_creation_limit,
    pr_creation_output_first,
    pr_creation_tool_provider,
    resolve_checked_out_pr,
    resolve_gitlab_repo_id,
    resolve_own_branch_pr,
)
from vibe.core.session.artifacts import (
    ChecksSummary,
    GitHubPullRequestArtifact,
    GitHubPullRequestDetails,
    GitLabMergeRequestArtifact,
    GitLabMergeRequestDetails,
    PullRequestLifecycleState,
    SessionArtifact,
    WorktreeArtifact,
)
from vibe.core.telemetry.session import SessionTelemetry
from vibe.core.types import SessionMetadata
from vibe.observability.logging import logger

__all__ = [
    "ArtifactRequestHandler",
    "AutoMergeError",
    "OpenedBySession",
    "PullRequestAttachError",
    "SessionArtifactService",
    "to_public_artifact",
    "with_cached_status",
]

# Only finished effects can carry a creation signal; a running or pending
# effect has no output to parse yet.
_PROCESSABLE_STATUSES = frozenset({"completed", "failed"})

# Telemetry payload vocabularies — enums and counters only, no URLs, repo names, PR
# numbers or hosts.
_DetectionStage = Literal[
    "command_parse",
    "output_extract",
    "repo_id_resolve",
    "coordinates_resolve",
    "persist",
]
_DetectionProvider = Literal["github", "gitlab", "unknown"]
_AttachSource = Literal["attached", "agent_attached"]
_ArtifactSource = Literal[
    "detected",
    "checked_out",
    "continued",
    "opened_in_worktree",
    "attached",
    "agent_attached",
]
OpenedBySession = Literal["created", "continued"]


@dataclasses.dataclass(slots=True)
class _DetectionAttempt:
    stage: _DetectionStage
    provider: _DetectionProvider = "unknown"


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


_CHECKS_WIRE_STATUS: dict[str, ChecksWireStatus] = {
    "pass": "passing",
    "fail": "failing",
    "pending": "pending",
    "none": "none",
}


# The provider's uppercase review-decision form, mapped to the wire's
# provider-neutral vocabulary (artifact/status.ts). Anything else — an
# unknown value or a missing decision — stores ``None``.
_REVIEW_DECISION_WIRE: dict[str, ReviewWireDecision] = {
    "APPROVED": "approved",
    "CHANGES_REQUESTED": "changes_requested",
    "REVIEW_REQUIRED": "review_required",
}


def with_cached_status(artifact: SessionArtifact) -> SessionArtifact:
    """The artifact with its status from the process's pull request cache.

    ``provider_updated_at`` is when the status was last read; ``pr_status``
    (the CLI's label) is derived from the same raw statuses as the clients'
    status. Without a cached read, the artifact stands as stored.
    """
    cached = pull_request_cache().get(artifact.external_key)
    return artifact if cached is None else _with_read(artifact, cached)


def _with_read(artifact: SessionArtifact, cached: CachedPullRequest) -> SessionArtifact:
    details = artifact.details
    if details is None:
        return artifact
    snapshot = cached.snapshot
    checks_status = (
        None if snapshot.checks is None else _CHECKS_WIRE_STATUS[snapshot.checks.state]
    )
    review_decision = _REVIEW_DECISION_WIRE.get(snapshot.review_decision or "")
    pr_status, pr_status_reason = derive_pr_status(
        snapshot.state, checks_status, review_decision, snapshot.merge_status
    )
    return artifact.model_copy(
        update={
            "display_title": snapshot.title or artifact.display_title,
            "details": details.model_copy(
                update={
                    "state": snapshot.state,
                    "is_in_merge_queue": snapshot.is_in_merge_queue,
                    "is_auto_merge_enabled": snapshot.is_auto_merge_enabled,
                    "source_branch": snapshot.source_branch or details.source_branch,
                    "target_branch": snapshot.target_branch or details.target_branch,
                    "author": snapshot.author or details.author,
                    "provider_created_at": snapshot.created_at,
                    "provider_updated_at": cached.read_at,
                    "provider_closed_at": snapshot.closed_at,
                    "provider_merged_at": snapshot.merged_at,
                    "merge_commit_sha": snapshot.merge_commit_sha,
                    "pr_status": pr_status,
                    "pr_status_reason": pr_status_reason,
                    "checks": snapshot.checks,
                    "checks_status": checks_status,
                    "optional_checks_status": (
                        None
                        if snapshot.optional_checks_state is None
                        else _CHECKS_WIRE_STATUS[snapshot.optional_checks_state]
                    ),
                    "review_decision": review_decision,
                    "merge_status": snapshot.merge_status,
                }
            ),
        }
    )


async def set_auto_merge(
    artifact: SessionArtifact, *, enabled: bool
) -> PublicSessionArtifact:
    """Turn the pull request's auto-merge on or off on GitHub, then read it
    back: the answer is GitHub's state, not the request's.
    """
    details = with_cached_status(artifact).details
    if (
        not isinstance(details, GitHubPullRequestDetails)
        or details.state not in {"open", "draft"}
        or details.pull_request_number is None
    ):
        raise AutoMergeError(
            "Auto-merge applies only to an open GitHub pull request", refused=True
        )
    cache = pull_request_cache()
    try:
        read = await cache.set_auto_merge(
            artifact.external_key, details, enabled=enabled
        )
    except GitHubRefusedError as exc:
        logger.info(
            "GitHub refused to change auto-merge",
            extra={"external_key": artifact.external_key, "reason": str(exc)},
        )
        raise AutoMergeError(str(exc), refused=True) from exc
    except ForgeSyncError as exc:
        logger.info(
            "Changing auto-merge failed",
            extra={"external_key": artifact.external_key, "reason": str(exc)},
        )
        raise AutoMergeError(str(exc), refused=False) from exc
    if read is not None:
        return _to_public(_with_read(artifact, read))
    # GitHub took the change but the read back was skipped or failed: read it
    # again as soon as the host allows, and answer with the change meanwhile.
    cache.refresh([artifact.external_key], full=True)
    public = to_public_artifact(artifact)
    assert public.details is not None
    return public.model_copy(
        update={
            "details": public.details.model_copy(
                update={"is_auto_merge_enabled": enabled}
            )
        }
    )


async def read_auto_merge(artifact: SessionArtifact) -> bool:
    """Whether GitHub has the pull request's auto-merge on, read now: the
    cache can predate a change made on github.com.

    Raises :class:`RequestFailure` only when GitHub cannot be read and
    auto-merge may be on.
    """
    details = artifact.details
    if (
        not isinstance(details, GitHubPullRequestDetails)
        or details.pull_request_number is None
    ):
        return False
    try:
        read = await pull_request_cache().read_now(artifact.external_key, details)
    except Exception:
        logger.info(
            "Reading auto-merge failed",
            extra={"external_key": artifact.external_key},
            exc_info=True,
        )
        read = None
    if read is not None:
        return (
            read.snapshot.state in {"open", "draft"}
            and read.snapshot.is_auto_merge_enabled is True
        )
    # A PR GitHub can no longer serve (deleted, access revoked, gh logged
    # out) must still be dismissable: block only when auto-merge may be on.
    # An open PR not read since this process started stays blocked: its
    # stored details hold no auto-merge state.
    cached = with_cached_status(artifact).details
    assert isinstance(cached, GitHubPullRequestDetails)
    may_be_on = cached.is_auto_merge_enabled is True or (
        cached.state in {"open", "draft"} and cached.is_auto_merge_enabled is None
    )
    if may_be_on:
        raise RequestFailure(
            ProtocolErrorCode.INVALID_REQUEST,
            "Couldn't check the pull request's auto-merge on GitHub, and it may "
            "be on. Check that you can open it on GitHub, then try again.",
        )
    logger.info(
        "Dismissing a pull request GitHub could not be read for",
        extra={"external_key": artifact.external_key, "state": cached.state},
    )
    return False


class AutoMergeError(Exception):
    def __init__(self, message: str, *, refused: bool) -> None:
        super().__init__(message)
        self.refused = refused


def _artifact_id(session_id: str, external_key: str) -> str:
    """One id per PR/MR per session, whichever service instance records it."""
    return str(uuid5(NAMESPACE_URL, f"{session_id}/{external_key}"))


def _github_external_key(host: str, owner: str, repo: str, number: int) -> str:
    return f"{host}/{owner}/{repo}/pull/{number}".lower()


def _gitlab_external_key(
    host: str, repo_id: int | None, project_path: str, iid: int
) -> str:
    """Stable dedupe key for a GitLab MR.

    Prefers the numeric ``repo_id`` (stable across group/project renames);
    falls back to ``project_path`` when ``glab`` could not resolve it.
    """
    if repo_id is not None:
        return f"{host}/{repo_id}/merge_requests/{iid}".lower()
    return f"{host}/{project_path}/-/merge_requests/{iid}".lower()


def _gitlab_mr_identity(host: str, project_path: str, iid: int) -> tuple[str, str, int]:
    """Identity for GitLab dedup that does not depend on repo_id resolution."""
    return (host.lower(), project_path.lower(), iid)


def _artifact_gitlab_identity(artifact: SessionArtifact) -> tuple[str, str, int] | None:
    if not isinstance(artifact, GitLabMergeRequestArtifact):
        return None
    details = artifact.details
    if details is None:
        return None
    return _gitlab_mr_identity(
        details.repo_host, details.project_path, details.merge_request_iid
    )


class SessionArtifactService:
    """Manages the artifact lifecycle for a single session."""

    def __init__(
        self,
        session_id: str,
        session_dir: Path,
        *,
        telemetry: SessionTelemetry | None = None,
        metadata_lock: asyncio.Lock | None = None,
        on_artifacts_changed: Callable[
            [list[SessionArtifact], list[SessionArtifact], list[WorktreeArtifact]], None
        ]
        | None = None,
    ) -> None:
        self._session_id = session_id
        self._session_dir = session_dir
        # Keyed by external_key — the stable dedupe key from the contract.
        self._artifacts: dict[str, SessionArtifact] = {}
        self._dismissed: dict[str, SessionArtifact] = {}
        self._worktrees: dict[str, WorktreeArtifact] = {}
        self._opened: dict[str, OpenedBySession] = {}
        self._dirty = False
        # Emission surface for the vibe.artifact_* events; None when the
        # session telemetry is unavailable (unit tests, non-adapter callers).
        self._telemetry = telemetry
        # Shared with the session adapter's metadata writes so artifact RMW
        # cannot race a full sidecar persist (and so in-memory metadata stays
        # aligned under the same lock).
        self._metadata_lock = metadata_lock
        self._on_artifacts_changed = on_artifacts_changed

    def load(self, metadata: SessionMetadata) -> None:
        """Seed from the session's persisted metadata (session start/resume).

        Synchronous: seeding reads the in-memory metadata model, no I/O.
        """
        for artifact in metadata.artifacts:
            self._artifacts[artifact.external_key] = artifact
        for artifact in metadata.dismissed_artifacts:
            self._dismissed[artifact.external_key] = artifact
        for worktree in metadata.worktrees:
            self._worktrees[worktree.path] = worktree
        self._dirty = False

    def list_artifacts(self) -> list[SessionArtifact]:
        """All artifacts, ordered by observation time then id."""
        return sorted(self._artifacts.values(), key=lambda a: (a.discovered_at, a.id))

    def list_dismissed(self) -> list[SessionArtifact]:
        return sorted(self._dismissed.values(), key=lambda a: (a.discovered_at, a.id))

    def find_dismissed(self, artifact_id: str) -> SessionArtifact | None:
        return next((a for a in self._dismissed.values() if a.id == artifact_id), None)

    def list_worktrees(self) -> list[WorktreeArtifact]:
        return sorted(self._worktrees.values(), key=lambda w: (w.discovered_at, w.id))

    async def record_worktree(
        self, *, path: Path, branch: str, repo_root: Path
    ) -> WorktreeArtifact | None:
        """Record a worktree the session created; None when already recorded."""
        key = str(path)
        if key in self._worktrees:
            return None
        worktree = WorktreeArtifact(
            id=str(uuid7()),
            session_id=self._session_id,
            path=key,
            branch=branch,
            repo_root=str(repo_root),
            discovered_at=_utcnow_iso(),
        )
        self._worktrees[key] = worktree
        self._dirty = True
        try:
            await self._persist()
        except Exception:
            logger.warning(
                "Failed to persist a session worktree; keeping in-memory copy",
                extra={"session_id": self._session_id},
                exc_info=True,
            )
        return worktree

    async def forget_worktree(self, path: Path) -> None:
        if self._worktrees.pop(str(path), None) is None:
            return
        self._dirty = True
        try:
            await self._persist()
        except Exception:
            logger.warning(
                "Failed to persist a forgotten session worktree",
                extra={"session_id": self._session_id},
                exc_info=True,
            )

    async def mark_viewed(self, artifact_ids: list[str]) -> list[SessionArtifact]:
        """Mark artifacts as viewed (Phase 3: the Desktop artifact panel).

        Idempotent and forgiving, mirroring the Code Web fetcher
        (``markViewedByIds`` with ``ignoreNotFound``): unknown ids are a
        silent no-op and an already-viewed artifact keeps its original
        ``viewed_at``. Returns the artifacts this call newly marked, in
        request order. Persistence is best-effort (B9): a failed write keeps
        the in-memory update.
        """
        by_id = {
            artifact.id: (key, artifact) for key, artifact in self._artifacts.items()
        }
        marked: list[SessionArtifact] = []
        already_viewed = 0
        for artifact_id in artifact_ids:
            entry = by_id.get(artifact_id)
            if entry is None:
                continue  # unknown id: silent no-op (cloud parity)
            external_key, artifact = entry
            if artifact.viewed_at is not None:
                already_viewed += 1
                continue
            artifact = artifact.model_copy(update={"viewed_at": _utcnow_iso()})
            self._artifacts[external_key] = artifact
            marked.append(artifact)
        if marked:
            self._dirty = True
            try:
                await self._persist()
            except Exception:
                logger.warning(
                    "Failed to persist viewed artifacts; keeping in-memory copy",
                    extra={"session_id": self._session_id},
                    exc_info=True,
                )
        self._record_mark_viewed(
            nb_artifacts=len(artifact_ids), nb_already_viewed=already_viewed
        )
        return marked

    async def dismiss(
        self,
        artifact_id: str,
        *,
        had_auto_fix: bool,
        had_archive_on_merge: bool,
        had_auto_merge: bool,
    ) -> SessionArtifact | None:
        # Looked up under the lock: a second dismiss of the same PR waiting
        # on it finds it gone and answers like a repeat.
        async with self._acquire_metadata_lock():
            artifact = next(
                (a for a in self._artifacts.values() if a.id == artifact_id), None
            )
            if artifact is None:
                return None
            key = artifact.external_key
            del self._artifacts[key]
            self._dismissed[key] = artifact
            self._dirty = True
            try:
                await self._persist_unlocked()
            except Exception:
                # A stored session's service is built per call: an unsaved
                # dismissal would be lost, so the client is told it failed.
                # Only this PR goes back: others recorded meanwhile stay.
                del self._dismissed[key]
                self._artifacts[key] = artifact
                if self._on_artifacts_changed is not None:
                    self._on_artifacts_changed(
                        self.list_artifacts(),
                        self.list_dismissed(),
                        self.list_worktrees(),
                    )
                raise
        if self._telemetry is not None:
            details = with_cached_status(artifact).details
            self._telemetry.record_artifact_dismissed(
                provider=artifact.provider,
                state=None if details is None else details.state,
                had_auto_fix=had_auto_fix,
                had_archive_on_merge=had_archive_on_merge,
                had_auto_merge=had_auto_merge,
            )
        return artifact

    async def carry_dismissed(self, dismissed: list[SessionArtifact]) -> None:
        for artifact in dismissed:
            key = artifact.external_key
            self._artifacts.pop(key, None)
            self._dismissed[key] = artifact.model_copy(
                update={
                    "id": _artifact_id(self._session_id, key),
                    "session_id": self._session_id,
                }
            )
        if not dismissed:
            return
        self._dirty = True
        try:
            await self._persist()
        except Exception:
            logger.warning(
                "Failed to persist carried dismissed artifacts; keeping in-memory copy",
                extra={"session_id": self._session_id},
                exc_info=True,
            )

    def _recorded(self) -> dict[str, SessionArtifact]:
        return {**self._dismissed, **self._artifacts}

    def opened_by_session(self, external_key: str) -> OpenedBySession | None:
        return self._opened.get(external_key)

    def watched(self) -> list[tuple[str, PullRequestDetails]]:
        """The PRs/MRs to keep fresh, for :meth:`PullRequestCache.watch`."""
        return [
            (artifact.external_key, artifact.details)
            for artifact in self._artifacts.values()
            if artifact.details is not None
        ]

    async def _read_new_artifact(self, artifact: SessionArtifact) -> SessionArtifact:
        """Read a freshly built artifact's PR/MR before it is announced.

        Each new artifact reads its PR/MR once, so the announced
        artifact carries its status (``to_public_artifact`` reads it from the
        cache). A failure is not fatal: the artifact stands with the partial
        data it was built with, and the next refresh fills the rest.
        """
        details = artifact.details
        if details is None:
            return artifact
        try:
            await pull_request_cache().read_now(artifact.external_key, details)
        except Exception:
            logger.debug(
                "Initial provider read failed; keeping partial artifact",
                extra={"session_id": self._session_id, "provider": artifact.provider},
                exc_info=True,
            )
        return artifact

    async def attach_github_pull_request(
        self,
        ref: GitHubPullRequestRef,
        *,
        attach_missing: bool = True,
        source: _AttachSource = "attached",
    ) -> tuple[SessionArtifact, bool]:
        """The session's artifact for a github.com pull request, and whether it
        was attached by this call. One GitHub cannot read is not attached, and
        neither is one the session does not show when *attach_missing* is off.
        """
        detected = DetectedPullRequest(
            provider="github",
            url=f"https://github.com/{ref.owner}/{ref.repo}/pull/{ref.number}",
            host="github.com",
            owner=ref.owner,
            repo=ref.repo,
            number=ref.number,
        )
        held = self._find_duplicate_key(detected)
        if (
            held is not None
            and attach_missing
            and source == "agent_attached"
            and held in self._dismissed
        ):
            return await self._restore_dismissed(held, detected.url, source)
        if held is not None:
            return self._held_for_attach(held, detected.url), False
        if not attach_missing:
            raise PullRequestAttachError(f"This session does not show {detected.url}")
        if find_cli_binary("gh") is None:
            raise PullRequestAttachError("The GitHub CLI (gh) is not installed")
        external_key = _compute_external_key(detected)
        details = self._build_artifact(detected, external_key).details
        assert details is not None
        cache = pull_request_cache()
        if await cache.read_now(external_key, details) is None:
            reason = (
                ": GitHub is rate limiting reads, try again in a few minutes"
                if cache.paused(details)
                else ""
            )
            raise PullRequestAttachError(f"Could not read {detected.url}{reason}")
        # The read above is in the cache, so recording does not read again.
        artifact = await self._record_new_artifact(
            detected, message_id=None, source=source, read=False
        )
        if artifact is not None:
            return artifact, True
        # Recorded by a shell effect or discovery while GitHub was read.
        held = self._find_duplicate_key(detected)
        if held is None:
            raise PullRequestAttachError(f"Could not attach {detected.url}")
        return self._held_for_attach(held, detected.url), False

    async def _restore_dismissed(
        self, key: str, url: str, source: _AttachSource
    ) -> tuple[SessionArtifact, bool]:
        async with self._acquire_metadata_lock():
            artifact = self._dismissed.pop(key, None)
            if artifact is None:
                held = self._artifacts.get(key)
                if held is None:
                    raise PullRequestAttachError(f"Could not attach {url}")
                return held, False
            self._artifacts[key] = artifact
            self._dirty = True
            try:
                await self._persist_unlocked()
            except Exception:
                del self._artifacts[key]
                self._dismissed[key] = artifact
                if self._on_artifacts_changed is not None:
                    self._on_artifacts_changed(
                        self.list_artifacts(),
                        self.list_dismissed(),
                        self.list_worktrees(),
                    )
                raise
        self._record_created(artifact, message_id=None, source=source)
        return await self._read_new_artifact(artifact), True

    def find_github_pull_requests(
        self, number: int, *, owner: str | None = None, repo: str | None = None
    ) -> list[SessionArtifact]:
        return [
            artifact
            for artifact in self.list_artifacts()
            if isinstance(details := artifact.details, GitHubPullRequestDetails)
            and details.repo_host.lower() == "github.com"
            and details.pull_request_number == number
            and (owner is None or details.repo_owner.lower() == owner.lower())
            and (repo is None or details.repo_name.lower() == repo.lower())
        ]

    def find_gitlab_merge_requests(self, iid: int) -> list[SessionArtifact]:
        return [
            artifact
            for artifact in self.list_artifacts()
            if isinstance(details := artifact.details, GitLabMergeRequestDetails)
            and details.merge_request_iid == iid
        ]

    def _held_for_attach(self, key: str, url: str) -> SessionArtifact:
        artifact = self._artifacts.get(key)
        if artifact is None:
            raise PullRequestAttachError(f"{url} was dismissed from this session")
        return artifact

    async def on_shell_effect(
        self,
        command: str,
        stdout: str,
        stderr: str,
        status: str,
        *,
        message_id: str | None = None,
        cwd: str | None = None,
        returncode: int | None = None,
    ) -> list[SessionArtifact]:
        """Inspect a finished shell effect. Returns the created artifacts.

        Called by the adapter when a ``bash``/``shell`` tool effect reaches a
        terminal state. One effect may create several PRs/MRs (a loop over
        ``gh pr create``). A ``gh pr checkout`` / ``glab mr checkout`` that
        exits 0 makes the PR/MR it checks out the session's too, as ``gh pr
        view`` / ``glab mr view`` resolve it in *cwd*. Returns an empty list
        when the effect is none of these, names no PR/MR, or every artifact
        already exists (dedup).

        *cwd* is the session's checkout: a reopen confirmation carries no
        URL, so missing coordinates (host, owner/repo, project path) are
        resolved from its remote.

        Emits ``vibe.artifact_detected`` when a PR/MR creation command is
        intercepted and ``vibe.artifact_created`` once the artifact is
        recorded. An unexpected error emits ``vibe.artifact_detection_failed``
        with the stage it failed at, then re-raises so the adapter's
        best-effort guard (B9) logs it — except persist failures, which stay
        local so the in-memory artifact still stands and the caller notifies.
        """
        if status not in _PROCESSABLE_STATUSES:
            return []
        attempt = _DetectionAttempt("command_parse")
        try:
            created_by = is_pr_creation_command(command)
            candidates: list[tuple[DetectedPullRequest, _ArtifactSource]] = []
            if created_by is not None:
                attempt.provider = created_by
                self._record_detected(
                    created_by,
                    cli_source=cli_binary_source(
                        "gh" if created_by == "github" else "glab"
                    ),
                    message_id=message_id,
                )
                attempt.stage = "output_extract"
                candidates.extend(
                    (
                        dataclasses.replace(
                            detected,
                            draft=extract_draft_from_command(
                                command, detected.provider
                            ),
                        ),
                        "detected",
                    )
                    for detected in extract_prs_from_output(
                        stdout,
                        stderr,
                        provider=created_by,
                        limit=pr_creation_limit(command),
                        from_start=pr_creation_output_first(command),
                    )
                )
            attempt.stage = "coordinates_resolve"
            checked_out = await self._checked_out(command, status, returncode, cwd)
            if created_by is None:
                if not checked_out:
                    return []
                attempt.provider = checked_out[0].provider
            candidates.extend((detected, "checked_out") for detected in checked_out)
            return await self._record_candidates(
                candidates, attempt, message_id=message_id, cwd=cwd
            )
        except Exception as exc:
            self._record_detection_failed(
                exc, provider=attempt.provider, stage=attempt.stage
            )
            raise

    async def on_tool_effect(
        self,
        tool_name: str,
        tool_input: Mapping[str, object],
        output_text: str,
        *,
        message_id: str | None = None,
    ) -> list[SessionArtifact]:
        provider = pr_creation_tool_provider(tool_name)
        if provider is None:
            return []
        attempt = _DetectionAttempt("output_extract", provider)
        try:
            self._record_detected(provider, cli_source="tool", message_id=message_id)
            detected = extract_pr_from_tool_result(provider, tool_input, output_text)
            if detected is None:
                logger.info(
                    "PR creation tool output names no PR",
                    extra={"session_id": self._session_id, "tool_name": tool_name},
                )
                return []
            return await self._record_candidates(
                [(detected, "detected")], attempt, message_id=message_id, cwd=None
            )
        except Exception as exc:
            self._record_detection_failed(
                exc, provider=attempt.provider, stage=attempt.stage
            )
            raise

    async def _record_candidates(
        self,
        candidates: list[tuple[DetectedPullRequest, _ArtifactSource]],
        attempt: _DetectionAttempt,
        *,
        message_id: str | None,
        cwd: str | None,
    ) -> list[SessionArtifact]:
        created: list[SessionArtifact] = []
        for detected, source in candidates:
            # GitLab: resolve the numeric repo_id best-effort via glab api
            # so the external key survives group/project renames.
            if (
                detected.provider == "gitlab"
                and detected.repo_id is None
                and detected.project_path is not None
            ):
                attempt.stage = "repo_id_resolve"
                repo_id = await resolve_gitlab_repo_id(
                    detected.host, detected.project_path
                )
                if repo_id is not None:
                    detected = dataclasses.replace(detected, repo_id=repo_id)

            # A reopen confirmation carries no URL: resolve the missing
            # coordinates (host, owner/repo, project path) from the
            # session's checkout remote.
            if detected.url == "" or not _has_complete_coordinates(detected):
                attempt.stage = "coordinates_resolve"
                resolved = await self._resolve_remote_coordinates(detected, cwd)
                if resolved is None:
                    logger.info(
                        "PR coordinates could not be resolved from the checkout",
                        extra={"session_id": self._session_id},
                    )
                    continue
                detected = resolved

            # The URL regexes guarantee these; the guard keeps the builder type-safe.
            if not _has_complete_coordinates(detected):
                continue

            attempt.stage = "persist"
            artifact = await self._record_new_artifact(
                detected, message_id=message_id, source=source
            )
            if artifact is not None:
                created.append(artifact)
        return created

    @staticmethod
    async def _checked_out(
        command: str, status: str, returncode: int | None, cwd: str | None
    ) -> list[DetectedPullRequest]:
        if status != "completed" or returncode not in {0, None}:
            return []
        resolved = [
            await resolve_checked_out_pr(checkout, cwd)
            for checkout in extract_checked_out_prs(command)
        ]
        return [detected for detected in resolved if detected is not None]

    async def on_branch_continued(
        self,
        branch: str,
        cwd: str,
        *,
        source: Literal["continued", "opened_in_worktree"] = "continued",
    ) -> list[SessionArtifact]:
        """Record the PR/MR of *branch*, checked out in the linked worktree *cwd*.

        A branch the session ``continued`` (``enter_worktree(branch=…)``) is
        the session's, as if it had checked it out; one it only opened in or
        moved to (``opened_in_worktree``) is listed, without the automation
        defaults. Only an open or draft PR/MR counts, so a reused branch name
        does not bring back a merged or closed one. A fork's PR/MR of the same
        branch name does not count either: on
        GitHub the PR's branch must live in the repository *cwd* pushes it to,
        on GitLab in the MR's own project. On open or move, a branch of this
        repository is not looked up again while the session lists an open
        PR/MR of it, as read from its provider within the refresh interval.
        """
        remote_url = await self._remote_url(cwd)
        provider = _remote_provider(remote_url) if remote_url else None
        if remote_url is None or provider is None:
            return []
        if source == "opened_in_worktree" and self._lists_open_pull_request_of(
            branch, _remote_repository(remote_url)
        ):
            return []
        detected = await resolve_own_branch_pr(provider, branch, cwd)
        if detected is None:
            return []
        if detected.provider == "github" and not await self._pushes_to(
            cwd, branch, f"{detected.owner}/{detected.repo}"
        ):
            return []
        if detected.provider == "gitlab" and detected.project_path is not None:
            repo_id = await resolve_gitlab_repo_id(detected.host, detected.project_path)
            if repo_id is not None:
                detected = dataclasses.replace(detected, repo_id=repo_id)
        artifact = await self._record_new_artifact(
            detected, message_id=None, source=source
        )
        return [] if artifact is None else [artifact]

    def _lists_open_pull_request_of(self, branch: str, repository: str | None) -> bool:
        if repository is None:
            return False
        for artifact in self._artifacts.values():
            cached = pull_request_cache().get(artifact.external_key)
            if (
                cached is None
                or not read_recently(cached)
                or _artifact_repository(artifact) != repository
            ):
                continue
            head_repository = cached.snapshot.source_repository
            if head_repository is not None and head_repository.lower() != repository:
                continue
            details = _with_read(artifact, cached).details
            if (
                details is not None
                and details.source_branch == branch
                and details.state in {"draft", "open"}
            ):
                return True
        return False

    async def _pushes_to(self, cwd: str, branch: str, repository: str) -> bool:
        def read() -> bool:
            try:
                with GitRepo.open(Path(cwd)) as repo:
                    return repo.pushes_to(branch, repository)
            except GitError:
                return False

        return await asyncio.to_thread(read)

    async def _remote_url(self, cwd: str) -> str | None:
        def read() -> str | None:
            try:
                with WorktreeRepository.open(Path(cwd)) as repo:
                    return repo.status().repo_url
            except Exception:
                logger.debug(
                    "Could not read the checkout remote for artifact detection",
                    extra={"session_id": self._session_id},
                    exc_info=True,
                )
                return None

        return await asyncio.to_thread(read)

    async def _resolve_remote_coordinates(
        self, detected: DetectedPullRequest, cwd: str | None
    ) -> DetectedPullRequest | None:
        """Fill a reopen detection's missing coordinates from the checkout.

        Reads the remote of the git repository at *cwd* in a thread. GitHub
        yields owner/repo/host and rebuilds the pull URL; GitLab yields the
        project path, host, and merge-request URL. Returns None when the
        remote is missing or does not match the detected provider — the
        caller skips the artifact rather than storing wrong coordinates.
        """
        if cwd is None:
            return None
        remote_url = await self._remote_url(cwd)
        if not remote_url:
            return None

        if detected.provider == "github":
            parsed = parse_github_url(remote_url)
            if parsed is None or detected.number is None:
                return None
            owner, repo = parsed
            host = parse_git_url(remote_url).host or "github.com"
            url = f"https://{host}/{owner}/{repo}/pull/{detected.number}"
            return dataclasses.replace(
                detected, url=url, host=host, owner=owner, repo=repo
            )

        url_parsed = parse_git_url(remote_url)
        if (
            not url_parsed.valid
            or "gitlab" not in (url_parsed.host or "").lower()
            or detected.iid is None
        ):
            return None
        host = url_parsed.host or "gitlab.com"
        path_parts = [
            part
            for part in (url_parsed.owner, *url_parsed.groups, url_parsed.repo)
            if part
        ]
        project_path = "/".join(path_parts)
        url = f"https://{host}/{project_path}/-/merge_requests/{detected.iid}"
        return dataclasses.replace(
            detected, url=url, host=host, project_path=project_path
        )

    @asynccontextmanager
    async def _acquire_metadata_lock(self) -> AsyncGenerator[None]:
        if self._metadata_lock is None:
            yield
            return
        async with self._metadata_lock:
            yield

    def _find_duplicate_key(self, detected: DetectedPullRequest) -> str | None:
        """Return an existing map key for this PR/MR, if any.

        GitLab ``external_key`` may use either ``repo_id`` or ``project_path``
        depending on whether ``glab api`` resolved; dedup by MR identity so the
        same merge request is never stored twice under both forms. The URL
        catches any other key form.
        """
        recorded = self._recorded()
        preferred = _compute_external_key(detected)
        if preferred in recorded:
            return preferred
        if detected.url:
            for key, artifact in recorded.items():
                if artifact.external_url == detected.url:
                    return key
        if detected.provider != "gitlab":
            return None
        assert detected.project_path is not None
        assert detected.iid is not None
        identity = _gitlab_mr_identity(
            detected.host, detected.project_path, detected.iid
        )
        for key, artifact in recorded.items():
            if _artifact_gitlab_identity(artifact) == identity:
                return key
        return None

    async def _record_new_artifact(
        self,
        detected: DetectedPullRequest,
        *,
        message_id: str | None,
        source: _ArtifactSource,
        read: bool = True,
    ) -> SessionArtifact | None:
        """Enrich, insert, persist, and notify under the optional metadata lock."""
        external_key = _compute_external_key(detected)
        artifact = self._build_artifact(detected, external_key)

        async with self._acquire_metadata_lock():
            duplicate_key = self._find_duplicate_key(detected)
            if duplicate_key is not None:
                logger.debug(
                    "Artifact already recorded, skipping duplicate",
                    extra={
                        "artifact_external_key": duplicate_key,
                        "session_id": self._session_id,
                    },
                )
                return None

            self._artifacts[external_key] = artifact
            self._dirty = True
            persist_error: BaseException | None = None
            try:
                await self._persist_unlocked()
            except Exception as exc:
                persist_error = exc

        if persist_error is not None:
            logger.warning(
                "Failed to persist session artifacts; keeping in-memory copy",
                extra={"session_id": self._session_id},
                exc_info=persist_error,
            )
            self._record_detection_failed(
                persist_error, provider=detected.provider, stage="persist"
            )
        match source:
            case "detected":
                self._opened[external_key] = "created"
            case "continued":
                self._opened[external_key] = "continued"
            case _:
                pass
        self._record_created(artifact, message_id=message_id, source=source)
        return await self._read_new_artifact(artifact) if read else artifact

    def _record_detected(
        self,
        provider: Literal["github", "gitlab"],
        *,
        cli_source: Literal["system", "bundled", "none", "tool"],
        message_id: str | None,
    ) -> None:
        if self._telemetry is None:
            return
        self._telemetry.record_artifact_detected(
            provider=provider,
            cli_source=cli_source,
            command_matched=True,
            message_id=message_id,
        )

    def _record_created(
        self,
        artifact: SessionArtifact,
        *,
        message_id: str | None,
        source: _ArtifactSource,
    ) -> None:
        if self._telemetry is None:
            return
        self._telemetry.record_artifact_created(
            provider=artifact.provider,
            is_draft=_artifact_is_draft(artifact),
            host_type=_artifact_host_type(artifact),
            repo_id_resolved=_artifact_repo_id_resolved(artifact),
            has_title=artifact.display_title is not None,
            message_id=message_id,
            source="checked_out" if source == "continued" else source,
        )

    def _record_mark_viewed(self, *, nb_artifacts: int, nb_already_viewed: int) -> None:
        """Emit ``vibe.artifact_mark_viewed``."""
        if self._telemetry is None:
            return
        self._telemetry.record_artifact_mark_viewed(
            nb_artifacts=nb_artifacts, nb_already_viewed=nb_already_viewed
        )

    def _record_detection_failed(
        self,
        error: BaseException,
        *,
        provider: _DetectionProvider,
        stage: _DetectionStage,
    ) -> None:
        if self._telemetry is None:
            return
        self._telemetry.record_artifact_detection_failed(
            error_type=type(error).__name__, provider=provider, stage=stage
        )

    def _build_artifact(
        self, detected: DetectedPullRequest, external_key: str
    ) -> SessionArtifact:
        # The title comes from the provider read that enriches the artifact
        # (enrich-from-birth): the command text cannot be read reliably (a
        # heredoc, a variable, shell quoting).
        state: PullRequestLifecycleState = "draft" if detected.draft else "open"
        discovered_at = _utcnow_iso()

        if detected.provider == "github":
            assert detected.owner is not None  # guarded by the caller
            assert detected.repo is not None
            assert detected.number is not None
            return GitHubPullRequestArtifact(
                id=_artifact_id(self._session_id, external_key),
                session_id=self._session_id,
                external_key=external_key,
                external_url=detected.url,
                display_title=None,
                discovered_at=discovered_at,
                details=GitHubPullRequestDetails(
                    repo_host=detected.host,
                    repo_owner=detected.owner,
                    repo_name=detected.repo,
                    pull_request_number=detected.number,
                    state=state,
                    # The enrichment fetch (enrich-from-birth) fills these
                    # right after; the artifact stands with partial data if
                    # that fetch fails.
                    source_branch="",
                    target_branch="",
                    author="",
                    provider_created_at=None,
                    provider_updated_at=None,
                    provider_closed_at=None,
                    provider_merged_at=None,
                    merge_commit_sha=None,
                    pr_status=None,
                    checks=None,
                ),
            )

        assert detected.project_path is not None  # guarded by the caller
        assert detected.iid is not None
        return GitLabMergeRequestArtifact(
            id=_artifact_id(self._session_id, external_key),
            session_id=self._session_id,
            external_key=external_key,
            external_url=detected.url,
            display_title=None,
            discovered_at=discovered_at,
            details=GitLabMergeRequestDetails(
                repo_host=detected.host,
                repo_id=detected.repo_id,
                project_path=detected.project_path,
                merge_request_iid=detected.iid,
                state=state,
                source_branch="",
                target_branch="",
                author="",
                provider_created_at=None,
                provider_updated_at=None,
                provider_closed_at=None,
                provider_merged_at=None,
                merge_commit_sha=None,
                pr_status=None,
                checks=None,
            ),
        )

    async def _persist(self) -> None:
        """Write artifacts into ``meta.json`` (read-modify-write).

        Raises on failure — the caller keeps the in-memory artifact, reports
        ``vibe.artifact_detection_failed`` (stage ``persist``) and still
        notifies (best-effort persistence, B9). A missing ``meta.json`` is
        not an error: the session is simply not persisted yet.

        When the adapter shares its metadata lock, the read-modify-write is
        serialized against the adapter's whole-file metadata writes so the
        two never lose each other's updates.
        """
        if not self._dirty:
            return
        async with self._acquire_metadata_lock():
            await self._persist_unlocked()

    async def _persist_unlocked(self) -> None:
        """Persist while the caller already holds ``_metadata_lock`` (if any)."""
        if not self._dirty:
            return
        if self._on_artifacts_changed is not None:
            self._on_artifacts_changed(
                self.list_artifacts(), self.list_dismissed(), self.list_worktrees()
            )
        await SessionDataStore(self._session_dir).patch_metadata_fields({
            "artifacts": [
                artifact.model_dump(mode="json") for artifact in self.list_artifacts()
            ],
            "dismissed_artifacts": [
                artifact.model_dump(mode="json") for artifact in self.list_dismissed()
            ],
            "worktrees": [
                worktree.model_dump(mode="json") for worktree in self.list_worktrees()
            ],
        })
        self._dirty = False


class PullRequestAttachError(Exception):
    pass


def _has_complete_coordinates(detected: DetectedPullRequest) -> bool:
    """Whether the detected PR/MR carries every field its variant requires."""
    if detected.provider == "github":
        return (
            detected.owner is not None
            and detected.repo is not None
            and detected.number is not None
        )
    return detected.project_path is not None and detected.iid is not None


def _remote_repository(remote_url: str) -> str | None:
    github = parse_github_url(remote_url)
    if github is not None:
        return f"{github[0]}/{github[1]}".lower()
    parsed = parse_git_url(remote_url)
    if not parsed.valid or not parsed.owner or not parsed.name:
        return None
    return "/".join([parsed.owner, *parsed.groups, parsed.name]).lower()


def _artifact_repository(artifact: SessionArtifact) -> str | None:
    details = artifact.details
    if isinstance(details, GitHubPullRequestDetails):
        return f"{details.repo_owner}/{details.repo_name}".lower()
    if isinstance(details, GitLabMergeRequestDetails):
        return details.project_path.lower()
    return None


def _remote_provider(remote_url: str) -> Literal["github", "gitlab"] | None:
    if parse_github_url(remote_url) is not None:
        return "github"
    parsed = parse_git_url(remote_url)
    if parsed.valid and "gitlab" in (parsed.host or "").lower():
        return "gitlab"
    return None


def _artifact_is_draft(artifact: SessionArtifact) -> bool:
    return artifact.details is not None and artifact.details.state == "draft"


def _artifact_repo_id_resolved(artifact: SessionArtifact) -> bool:
    """GitLab only — GitHub artifacts have no repo_id concept."""
    if not isinstance(artifact, GitLabMergeRequestArtifact):
        return False
    return artifact.details is not None and artifact.details.repo_id is not None


def _artifact_host_type(
    artifact: SessionArtifact,
) -> Literal["github_com", "gitlab_com", "enterprise"]:
    """Classify the host without leaking its name (telemetry payload)."""
    details = artifact.details
    host = details.repo_host if details is not None else ""
    if artifact.provider == "github" and host == "github.com":
        return "github_com"
    if artifact.provider == "gitlab" and host == "gitlab.com":
        return "gitlab_com"
    return "enterprise"


def _compute_external_key(detected: DetectedPullRequest) -> str:
    if detected.provider == "github":
        assert detected.owner is not None
        assert detected.repo is not None
        assert detected.number is not None
        return _github_external_key(
            detected.host, detected.owner, detected.repo, detected.number
        )
    assert detected.project_path is not None
    assert detected.iid is not None
    return _gitlab_external_key(
        detected.host, detected.repo_id, detected.project_path, detected.iid
    )


# --- Wire projection (Code Web contract shape) ---


def _to_public_checks(checks: ChecksSummary | None) -> PublicChecksSummary | None:
    """Project the storage checks model onto its wire shape — Pydantic does
    not coerce between distinct model classes, so the conversion is explicit.
    """
    if checks is None:
        return None
    return PublicChecksSummary(
        state=checks.state,
        checked_at=checks.checked_at,
        checks=[
            PublicCheckStatus(name=check.name, status=check.status, url=check.url)
            for check in checks.checks
        ],
    )


def _enrichment_fields(
    details: GitHubPullRequestDetails | GitLabMergeRequestDetails,
) -> dict[str, Any]:
    return {
        "source_branch": details.source_branch,
        "target_branch": details.target_branch,
        "author": details.author,
        "state": details.state,
        "is_in_merge_queue": details.is_in_merge_queue,
        "is_auto_merge_enabled": details.is_auto_merge_enabled,
        "provider_created_at": details.provider_created_at,
        "provider_updated_at": details.provider_updated_at,
        "provider_closed_at": details.provider_closed_at,
        "provider_merged_at": details.provider_merged_at,
        "merge_commit_sha": details.merge_commit_sha,
        "pr_status": details.pr_status,
        "pr_status_reason": details.pr_status_reason,
        "checks": _to_public_checks(details.checks),
        "checks_status": details.checks_status,
        "optional_checks_status": details.optional_checks_status,
        "review_decision": details.review_decision,
        "merge_status": details.merge_status,
    }


def _to_public_details(
    artifact: SessionArtifact,
) -> PublicPullRequestArtifactDetails | None:
    details = artifact.details
    if details is None:
        return None
    if artifact.provider == "github":
        assert isinstance(details, GitHubPullRequestDetails)
        return PublicGitHubPullRequestDetails(
            repo_host=details.repo_host,
            repo_owner=details.repo_owner,
            repo_name=details.repo_name,
            pull_request_number=details.pull_request_number,
            **_enrichment_fields(details),
        )
    assert isinstance(details, GitLabMergeRequestDetails)
    return PublicGitLabMergeRequestDetails(
        repo_host=details.repo_host,
        repo_id=details.repo_id,
        project_path=details.project_path,
        merge_request_iid=details.merge_request_iid,
        **_enrichment_fields(details),
    )


def to_public_artifact(artifact: SessionArtifact) -> PublicSessionArtifact:
    """Project a stored artifact onto its wire (camelCase) form, with its
    status as last read from its provider (:func:`with_cached_status`).
    """
    return _to_public(with_cached_status(artifact))


def _to_public(artifact: SessionArtifact) -> PublicSessionArtifact:
    return PublicSessionArtifact(
        id=artifact.id,
        session_id=artifact.session_id,
        provider=artifact.provider,
        external_key=artifact.external_key,
        external_url=artifact.external_url,
        display_title=artifact.display_title,
        discovered_at=artifact.discovered_at,
        viewed_at=artifact.viewed_at,
        details=_to_public_details(artifact),
    )


def to_public_worktree(worktree: WorktreeArtifact) -> PublicWorktreeArtifact:
    # Kept apart from the stored model like PRs are: the wire is camelCase and
    # must not change when meta.json does.
    return PublicWorktreeArtifact.model_validate(worktree.model_dump())


class ArtifactRequestHandler:
    """Serves the ``artifacts/`` RPC namespace for one session.

    Mirrors the ``review/`` handler shape: constructed by the session adapter
    with its dependencies, dispatched per method. The service answers from the
    persisted artifacts whether PR monitoring is on or off; the flag gates
    detection and provider reads. ``artifacts/sync`` is the host's
    (``SessionBackendHostArtifacts.sync_artifacts``).

    ``emit_updated`` announces each artifact a ``markViewed`` call newly marks
    (the ``artifacts/updated`` notification); the adapter supplies it because
    only the adapter owns the notification surface. When it is ``None`` the
    marking still happens, the updates are just not announced.
    """

    def __init__(
        self,
        artifact_service: SessionArtifactService | None,
        require_session: Callable[[str], None],
        *,
        emit_updated: Callable[[SessionArtifact], Awaitable[None]] | None = None,
    ) -> None:
        self._artifact_service = artifact_service
        self._require_session = require_session
        self._emit_updated = emit_updated

    async def dispatch(self, method: str, raw_params: dict[str, Any]) -> DispatchResult:
        match method:
            case "artifacts/list":
                params = validate_params(ArtifactsListParams, raw_params)
                self._require_session(params.session_id)
                artifacts = (
                    self._artifact_service.list_artifacts()
                    if self._artifact_service is not None
                    else []
                )
                worktrees = (
                    self._artifact_service.list_worktrees()
                    if self._artifact_service is not None
                    else []
                )
                response: ProtocolModel = ArtifactsListResponse(
                    artifacts=[to_public_artifact(a) for a in artifacts],
                    worktrees=[to_public_worktree(w) for w in worktrees],
                )
            case "artifacts/markViewed":
                params = validate_params(ArtifactsMarkViewedParams, raw_params)
                self._require_session(params.session_id)
                marked = (
                    await self._artifact_service.mark_viewed(params.artifact_ids)
                    if self._artifact_service is not None
                    else []
                )
                if self._emit_updated is not None:
                    for artifact in marked:
                        await self._emit_updated(artifact)
                response = EmptyResponse()
            case _:
                raise method_not_found(method)
        return DispatchResult(response)
