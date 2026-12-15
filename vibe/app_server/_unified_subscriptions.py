"""PR auto-fix for a loaded Unified session in Vibe Desktop: its
subscriptions, and the delivery of their events as context that starts a turn
in the idle session.

The turn starts first and the ledger is written next, so an event is never
lost: one that finds the session busy, or that a crash cut before the ledger,
is delivered again at the session's next idle moment.

The session's own file stores whether auto-fix is on, the ledger, and a pause:
the checkout left the PR branch, or the wake-ups stopped solving anything
(read from what the ledger's latest delivery handled) or ran too long since
the user last wrote (counted from the session's history). Only the session
writes it. Which session owns a PR lives in the subscription index; any other
session shows as superseded.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from datetime import datetime, timedelta
from functools import partial
import hashlib
from pathlib import Path
import secrets
from typing import TYPE_CHECKING, Literal

from vibe.app_server._context_turn import ContextTurnStartParams
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._pr_archive_on_merge import (
    SetPrArchiveOnMergeArgs,
    SetPrArchiveOnMergeResult,
)
from vibe.app_server._pr_attach import (
    AttachPullRequestArgs,
    AttachPullRequestResult,
    DetachPullRequestArgs,
    DetachPullRequestResult,
)
from vibe.app_server._pr_auto_fix import (
    PullRequestToolError,
    SetPrAutoFixArgs,
    SetPrAutoFixResult,
    authored_by_gh_account,
    checkout_pull_request,
    gh_account_authorship,
    github_reference,
    parse_pull_request_reference,
    pull_request_url,
)
from vibe.app_server._pr_auto_merge import SetPrAutoMergeArgs, SetPrAutoMergeResult
from vibe.app_server._pull_request_cache import (
    CachedPullRequest,
    PullRequestDetails,
    pull_request_cache,
)
from vibe.app_server._session_artifacts import (
    AutoMergeError,
    PullRequestAttachError,
    set_auto_merge,
)
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_subscriptions import (
    SUBSCRIPTIONS_FILE,
    SessionSubscriptions,
    SubscriptionStoreError,
    read_stored_subscriptions,
)
from vibe.app_server._subscription_index import (
    SubscriptionIndex,
    SubscriptionIndexError,
    subscription_index,
)
from vibe.app_server._untyped_prompts import SUBSCRIPTION_EVENT_DISPLAY_BLOCK
from vibe.app_server._utils import now_ms
from vibe.app_server._wake_entry import WakeEntry
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    ProtocolErrorCode,
    PublicSubscription,
    SubscriptionsListParams,
    SubscriptionsListResponse,
    SubscriptionsSetParams,
    SubscriptionsSetResponse,
    SubscriptionsUpdatedParams,
    TurnStartParams,
)
from vibe.core.git.errors import GitError
from vibe.core.git.forge_sync import GitHubPullRequestRef, PullRequestSnapshot
from vibe.core.git.remote import names_github_repository
from vibe.core.git.repo import GitRepo
from vibe.core.session.artifacts import GitHubPullRequestDetails
from vibe.core.subscriptions import (
    MAX_STALLED_WAKES,
    MAX_WAKE_TURNS,
    EnabledBy,
    GitHubPullRequestSource,
    GuardVerdict,
    Subscription,
    SubscriptionEvent,
    evaluate_guards,
    github_pull_request_routing_key,
    last_delivered,
    wake_progress,
)
from vibe.observability.logging import logger
from vibe.user_content import UserDisplayContent

if TYPE_CHECKING:
    from vibe.app_server._config_changes import ConfigChanges
    from vibe.app_server._runtime_session_port import RuntimeSessionPort
    from vibe.app_server._session_artifacts import SessionArtifactService
    from vibe.app_server._session_backend_services import SessionBackendServices
    from vibe.core.config import VibeConfigSchema
    from vibe.core.session.artifacts import SessionArtifact
    from vibe.core.telemetry.session import SessionTelemetry
    from vibe.core.trusted_folders import TrustedFoldersManager
    from vibe.core.types import SessionMetadata

__all__ = [
    "SUBSCRIPTION_EVENT_DISPLAY_BLOCK",
    "SubscriptionsAdapter",
    "apply_enabled",
    "apply_set",
    "archive_due",
    "archive_waiting",
    "archived_session_error",
    "auto_fixable_keys",
    "clear_archive_on_merge_at",
    "logged",
    "project_subscription",
    "publish_subscribed_keys",
    "pull_request_routing_keys",
]

_SOURCE = GitHubPullRequestSource()
_CHECKOUT_MISMATCH_KIND = "pull_request.checkout_mismatch"
_CREATION_DETECTION_WINDOW = timedelta(minutes=15)


def project_subscription(
    subscription: Subscription, *, owned: bool = True
) -> PublicSubscription:
    """``owned`` is false when another session, or none, owns the PR: auto-fix
    shows off here, and turning it on takes the PR over.
    """
    if subscription.enabled and not owned:
        return PublicSubscription(
            external_key=subscription.external_key,
            enabled=False,
            state="paused",
            pause_reason="superseded",
            archive_on_merge=subscription.archive_on_merge is not None,
            enabled_by=subscription.enabled_by,
            archive_on_merge_by_default=_archive_by_default(subscription),
        )
    return PublicSubscription(
        external_key=subscription.external_key,
        enabled=subscription.enabled,
        state=subscription.state,
        pause_reason=subscription.pause_reason,
        archive_on_merge=subscription.archive_on_merge is not None,
        enabled_by=subscription.enabled_by,
        archive_on_merge_by_default=_archive_by_default(subscription),
    )


def _archive_by_default(subscription: Subscription) -> bool:
    return (
        subscription.archive_on_merge is not None
        and subscription.archive_on_merge.by_default
    )


def archive_waiting(subscription: Subscription) -> bool:
    return subscription.archive_on_merge is not None


def archive_due(subscriptions: Sequence[Subscription]) -> bool:
    checked = [item.archive_on_merge for item in subscriptions if item.archive_on_merge]
    return bool(checked) and all(
        archive.pull_request_state == "merged" for archive in checked
    )


async def publish_subscribed_keys(index: SubscriptionIndex) -> None:
    """Tell the PR cache which PRs need their comments and reviews read."""
    pull_request_cache().set_subscribed(await index.subscribed_external_keys())


def _routing_key(details: PullRequestDetails) -> str | None:
    if (
        not isinstance(details, GitHubPullRequestDetails)
        or details.pull_request_number is None
    ):
        return None
    return github_pull_request_routing_key(
        f"{details.repo_owner}/{details.repo_name}", details.pull_request_number
    )


def _checkout_matches(
    cwd: str | None, snapshot: PullRequestSnapshot, trust_store: TrustedFoldersManager
) -> bool:
    """The checkout is on the PR's branch, clean, and pushes it to the
    repository the PR's branch lives in: a fork's PR from a branch of the same
    name is someone else's.
    """
    if cwd is None or snapshot.source_repository is None:
        return False
    try:
        with GitRepo.open(Path(cwd), trust_store=trust_store) as repo:
            return (
                repo.branch() == snapshot.source_branch
                and not repo.has_uncommitted_changes()
                and repo.pushes_to(snapshot.source_branch, snapshot.source_repository)
            )
    except GitError:
        return False


def _move_advice(
    cwd: str | None,
    branch: str,
    repository: str | None,
    trust_store: TrustedFoldersManager,
    *,
    moves_itself: bool = False,
) -> str:
    # `enter_worktree` checks a local branch out as it is, continues `origin`'s
    # otherwise, and starts a new branch when the branch is checked out
    # already.
    if cwd is None or repository is None:
        return "Tell the user."
    try:
        with GitRepo.open(Path(cwd), trust_store=trust_store) as repo:
            current = repo.branch()
            dirty = current == branch and repo.has_uncommitted_changes()
            elsewhere = next(
                (record.root for record in repo.records() if record.branch == branch),
                None,
            )
            reachable = (
                repo.pushes_to(branch, repository)
                if repo.branch_exists(branch)
                else _origin_is(repo, repository)
            )
    except GitError:
        return "Tell the user."
    if not reachable:
        return _fork_advice(branch, repository)
    if current == branch:
        return (
            "This checkout is on that branch with uncommitted changes: ask the "
            "user to commit or stash them."
            if dirty
            else "Tell the user."
        )
    if elsewhere is not None:
        return (
            f"`{branch}` is checked out at {elsewhere} already, and "
            "`enter_worktree` would start a new branch: tell the user auto-fix "
            "acts only for a session working there."
        )
    return _move_there(branch, moves_itself=moves_itself)


def _move_there(branch: str, *, moves_itself: bool) -> str:
    if moves_itself:
        return (
            f"Move there with `enter_worktree` and branch `{branch}`, then tell "
            "the user."
        )
    return f"Offer the user to move there with `enter_worktree` and branch `{branch}`."


def _origin_is(repo: GitRepo, repository: str) -> bool:
    try:
        url = repo.run("remote", "get-url", "origin")
    except GitError:
        return False
    return url is not None and names_github_repository(url.strip(), repository)


def _fork_advice(branch: str, repository: str) -> str:
    return (
        f"`enter_worktree` would not give a checkout that pushes `{branch}` to "
        f"{repository}: tell the user auto-fix needs one that does (for a fork's "
        "pull request, one `gh pr checkout` makes)."
    )


async def auto_fixable_keys(
    watched: list[tuple[str, PullRequestDetails]],
    cwd: str | None,
    trust_store: TrustedFoldersManager,
) -> list[str]:
    """The PRs auto-fix can be turned on for: GitHub PRs whose last read says
    their branch lives in the repository this checkout pushes it to, not a
    fork's PR from a branch of the same name. One not read yet waits for its
    first read, which follows its discovery within a pass.
    """
    keys = list(pull_request_routing_keys(watched))
    cache = pull_request_cache()
    read = {
        key: entry.snapshot for key in keys if (entry := cache.get(key)) is not None
    }
    if not read:
        return []
    pushed = await asyncio.to_thread(_pushed_from_checkout, read, cwd, trust_store)
    return [key for key in keys if key in pushed]


def _pushes_branch(
    snapshot: PullRequestSnapshot, cwd: str | None, trust_store: TrustedFoldersManager
) -> bool | None:
    if cwd is None or snapshot.source_repository is None:
        return False
    try:
        with GitRepo.open(Path(cwd), trust_store=trust_store) as repo:
            return repo.pushes_to(snapshot.source_branch, snapshot.source_repository)
    except GitError:
        return None


def _in_linked_worktree(cwd: str | None, trust_store: TrustedFoldersManager) -> bool:
    if cwd is None:
        return False
    try:
        with GitRepo.open(Path(cwd), trust_store=trust_store) as repo:
            return repo.is_linked_worktree()
    except GitError:
        return False


def _pushed_from_checkout(
    read: Mapping[str, PullRequestSnapshot],
    cwd: str | None,
    trust_store: TrustedFoldersManager,
) -> set[str]:
    if cwd is None:
        return set()
    try:
        with GitRepo.open(Path(cwd), trust_store=trust_store) as repo:
            return {
                key
                for key, snapshot in read.items()
                if snapshot.source_repository is not None
                and repo.pushes_to(snapshot.source_branch, snapshot.source_repository)
            }
    except GitError:
        return set()


class SubscriptionsAdapter:
    """The subscriptions half of the Unified backend adapter."""

    _closed: bool
    _subscriptions: SessionSubscriptions
    _subscriptions_lock: asyncio.Lock
    _subscription_tasks: set[asyncio.Task[None]]
    _auto_merge_default_asking: set[str]
    # While the session follows config changes: whether it offered auto-fix
    # last, and how to stop following.
    _subscriptions_offered: bool
    _stop_following_config: Callable[[], None] | None
    # The session this one replaces on screen, until this one is saved: the
    # source keeps its claims till then, and this session delivers for it.
    _carried_from: str | None
    _wake_entry: WakeEntry
    # Whether an open session carries this one, set by the host that holds both.
    _carried_elsewhere: Callable[[], bool]
    _last_subscriptions_update: tuple[bool, list[PublicSubscription], list[str]] | None
    _archiving_after_merge: bool
    _pending_startup_notices: list[tuple[str, str]]
    _storage_root: str
    # Keys of what this process already reported, so an event read on every
    # poll is counted once.
    _auto_fix_reported: set[str]

    if TYPE_CHECKING:
        _session: RuntimeSessionPort
        _metadata: SessionMetadata | None
        _artifact_service: SessionArtifactService
        _services: SessionBackendServices | None
        _worktree_trust_store: TrustedFoldersManager
        _session_telemetry: SessionTelemetry

        @property
        def session_id(self) -> str: ...

        @property
        def cwd(self) -> str | None: ...

        async def _prepare_subscription_turn(self) -> None: ...

        async def _start_subscription_turn(
            self, params: TurnStartParams
        ) -> Callable[[], Awaitable[None]] | None: ...

        async def _stays_after_merge(self) -> bool: ...

        async def _archive_after_merge(self) -> bool: ...

        async def _cleared_into_saved_session(self) -> bool: ...

        def _session_dir(self) -> Path: ...

        def _persists_to_disk(self) -> bool: ...

        def _subscriptions_config(self) -> VibeConfigSchema: ...

        def _runs_in_desktop(self) -> bool: ...

        def _config_changes(self) -> ConfigChanges: ...

        async def _emit_artifact_created(self, artifact: SessionArtifact) -> None: ...

        def watch_pull_requests(self) -> None: ...

        def _check_pull_request_list(self) -> None: ...

        async def dismiss_artifact(
            self, artifact: SessionArtifact, *, github_auto_merge: bool = True
        ) -> None: ...

    @property
    def has_subscription_work(self) -> bool:
        return bool(self._subscription_tasks)

    def subscriptions_available(self) -> bool:
        config = self._subscriptions_config()
        return (
            config.enable_pr_monitoring
            and config.experimental_enable_pr_auto_fix
            and self._runs_in_desktop()
        )

    def _archived(self) -> bool:
        return self._metadata is not None and self._metadata.archived_at is not None

    # --- Lifecycle -----------------------------------------------------------

    async def restore_subscriptions(self) -> None:
        try:
            await self._subscriptions.restore()
            return
        except SubscriptionStoreError as exc:
            try:
                quarantine_path = await self._subscriptions.quarantine_corrupt_store()
            except SubscriptionStoreError as recovery_exc:
                raise SessionBackendError(
                    ProtocolErrorCode.INTERNAL_ERROR, f"{exc}. {recovery_exc}"
                ) from recovery_exc
            logger.warning("Quarantined corrupt subscriptions", exc_info=exc)
        # Which PRs had auto-fix on, and what was already handled, is lost:
        # each PR shows auto-fix paused until the user turns it on again. No
        # pause is reported: most of these PRs never had auto-fix on.
        await self._subscriptions.replace([
            _new_subscription(external_key, routing_key).model_copy(
                update={
                    "enabled": False,
                    "state": "paused",
                    "pause_reason": "store_corrupt",
                }
            )
            for external_key, routing_key in self._pull_request_keys()
        ])
        self._pending_startup_notices.append((
            "Saved PR auto-fix settings could not be restored. Auto-fix is off"
            f" for this session's pull requests; the file was preserved at"
            f" {quarantine_path}.",
            "warning",
        ))

    async def copy_subscriptions_from_fork(self, source_session_id: str) -> None:
        try:
            await self._subscriptions.copy_from_fork(
                self._subscriptions_path(source_session_id)
            )
        except SubscriptionStoreError as exc:
            raise SessionBackendError(
                ProtocolErrorCode.INTERNAL_ERROR, str(exc)
            ) from exc

    async def carry_subscriptions_from(self, source_session_id: str) -> None:
        """Take over auto-fix from the session this one replaces on screen, so
        the hidden source is never woken for its PRs.
        """
        index = subscription_index()
        source_path = self._subscriptions_path(source_session_id)
        indexed = self._indexed()
        try:
            if indexed:
                # Moved before the copy: the source stops delivering, so the
                # ledger it copies is the last one it writes.
                owned = await index.transfer(source_session_id, self.session_id)
            else:
                # Not saved yet: a claim on a session that may never reach the
                # disk would outlive it. Its first save takes the claims over.
                self._carried_from = source_session_id
                owners = await index.owners()
                owned = frozenset(
                    key for key, owner in owners.items() if owner == source_session_id
                )
        except SubscriptionIndexError:
            # The rewind or clear already wrote its files: it goes on, with
            # auto-fix off here until the user turns it on again.
            logger.warning(
                "Could not carry PR auto-fix over, session_id=%s source=%s",
                self.session_id,
                source_session_id,
                exc_info=True,
            )
            self._carried_from = None
            indexed = False
            owned = frozenset()
        try:
            await self._subscriptions.carry_over(source_path, owned.__contains__)
        except SubscriptionStoreError as exc:
            if indexed:
                # The source keeps its PRs, and its entries back from its file.
                await index.transfer(self.session_id, source_session_id)
                await index.update(
                    source_session_id,
                    await asyncio.to_thread(read_stored_subscriptions, source_path),
                )
            self._carried_from = None
            raise SessionBackendError(
                ProtocolErrorCode.INTERNAL_ERROR, str(exc)
            ) from exc
        try:
            await self._publish_to_index()
            await publish_subscribed_keys(index)
        except SubscriptionIndexError:
            logger.warning(
                "Could not publish carried PR auto-fix, session_id=%s",
                self.session_id,
                exc_info=True,
            )

    async def give_up_archive_on_merge(self) -> None:
        # A rewind's fork, saved already, waits for the merge instead: this
        # session, hidden, must not archive itself nor the sessions it started.
        # Its index entry went with the carry (``SubscriptionIndex.transfer``).
        try:
            async with self._subscriptions_lock:
                await self._subscriptions.clear_archive_on_merge()
        except SubscriptionStoreError:
            logger.warning(
                "Could not hand archive-on-merge over, session_id=%s",
                self.session_id,
                exc_info=True,
            )

    def start_subscriptions(self) -> None:
        if self._stop_following_config is None:
            # A GrowthBook cohort or a setting can turn auto-fix on or off
            # while the session is open.
            self._subscriptions_offered = self.subscriptions_available()
            self._stop_following_config = self._config_changes().subscribe(
                self._config_changed
            )
        if not self.subscriptions_available() or self._archived():
            return
        self._spawn_subscription_task(self._load_subscriptions())

    def _config_changed(self) -> None:
        available = self.subscriptions_available()
        if self._closed or available == self._subscriptions_offered:
            return
        self._subscriptions_offered = available
        if available and not self._archived():
            self._spawn_subscription_task(self._load_subscriptions())
        self._spawn_subscription_task(self._emit_subscriptions_updated())

    async def _load_subscriptions(self) -> None:
        async with self._subscriptions_lock:
            await self._apply_budget()
        await self._publish_to_index()
        self.evaluate_cached_subscriptions()

    def evaluate_cached_subscriptions(self, *, after_turn: bool = False) -> None:
        """Evaluate each subscribed PR from its last read: an event read while
        the session was not loaded is delivered now.
        """
        if not self.subscriptions_available():
            return
        cache = pull_request_cache()
        for subscription in self._subscriptions.snapshot():
            if (
                not subscription.is_evaluated
                and not archive_waiting(subscription)
                and not subscription.default_pending
                and not subscription.auto_merge_default_pending
            ):
                continue
            entry = cache.get(subscription.external_key)
            if entry is not None:
                self.subscription_read(entry, replayed=after_turn)

    def subscription_read(
        self, entry: CachedPullRequest, *, replayed: bool = False
    ) -> None:
        subscription = self._subscriptions.find(entry.external_key)
        if subscription is None or self._closed:
            return
        if subscription.default_pending or subscription.auto_merge_default_pending:
            self._spawn_subscription_task(self._apply_defaults(entry))
            if subscription.default_pending:
                return
        if subscription.is_evaluated:
            self._spawn_subscription_task(
                self._evaluate_subscription(
                    entry.external_key, entry.snapshot, replayed=replayed
                )
            )
        if not archive_waiting(subscription):
            return
        match entry.snapshot.state:
            case "merged" | "closed" as state:
                self._spawn_subscription_task(
                    self._evaluate_archive(entry.external_key, state)
                )
            case _:
                pass

    async def stop_subscriptions(self) -> None:
        if self._stop_following_config is not None:
            self._stop_following_config()
            self._stop_following_config = None
        tasks = list(self._subscription_tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except BaseException:
                continue

    async def subscriptions_archive_changed(self, *, archived: bool) -> None:
        if archived:
            try:
                async with self._subscriptions_lock:
                    # Any archive answers the switch: unarchived, it starts
                    # unchecked.
                    await self._subscriptions.clear_archive_on_merge()
            except SubscriptionStoreError:
                logger.warning("Could not clear archive-on-merge", exc_info=True)
        index = subscription_index()
        try:
            if archived:
                await index.archive(self.session_id)
            else:
                await index.unarchive(self.session_id, self._subscriptions.snapshot())
            await publish_subscribed_keys(index)
        except SubscriptionIndexError:
            # The archive itself is saved; only who owns the PRs is stale.
            logger.warning(
                "Could not update PR auto-fix ownership on archive, session_id=%s",
                self.session_id,
                exc_info=True,
            )
        if not archived:
            self.evaluate_cached_subscriptions()

    def subscription_turn_ended(self, *, completed: bool) -> None:
        """A turn ended: a wake turn may have spent the budget, a user turn
        may have lifted its pause.
        """
        if not self.subscriptions_available() or not self._subscriptions.snapshot():
            return
        self._spawn_subscription_task(self._after_turn(completed=completed))

    async def _after_turn(self, *, completed: bool) -> None:
        async with self._subscriptions_lock:
            await self._apply_budget()
        await self._emit_subscriptions_updated()
        # A failed or stopped turn is left for the user: the events that came
        # meanwhile wait for the next evaluation. A merge it held back does not.
        if completed:
            self.evaluate_cached_subscriptions(after_turn=True)
        else:
            await self._recheck_archive()

    # --- RPCs ----------------------------------------------------------------

    async def list_subscriptions(
        self, params: SubscriptionsListParams
    ) -> SubscriptionsListResponse:
        return SubscriptionsListResponse(
            available=self.subscriptions_available(),
            subscriptions=await self._projected_subscriptions(),
            auto_fixable=await self._auto_fixable(),
        )

    async def set_subscription(
        self, params: SubscriptionsSetParams, *, by: EnabledBy = "user"
    ) -> SubscriptionsSetResponse:
        response = await self._set_subscription(params, by=by)
        entry = pull_request_cache().get(params.external_key)
        if params.enabled and entry is not None:
            self._spawn_subscription_task(
                self._pause_off_checkout(params.external_key, entry.snapshot)
            )
        return response

    async def _set_subscription(
        self, params: SubscriptionsSetParams, *, by: EnabledBy
    ) -> SubscriptionsSetResponse:
        if not self.subscriptions_available():
            raise SessionBackendError(
                ProtocolErrorCode.INVALID_REQUEST,
                "PR auto-fix is not available for this session.",
            )
        if (params.enabled or params.archive_on_merge) and self._archived():
            raise archived_session_error()
        routing_key = dict(self._pull_request_keys()).get(params.external_key)
        if routing_key is None or (
            params.enabled and params.external_key not in await self._auto_fixable()
        ):
            raise SessionBackendError(
                ProtocolErrorCode.INVALID_PARAMS,
                f"Auto-fix is not available for {params.external_key} in this session.",
            )
        subscription = await self._apply_subscription(params, routing_key, by=by)
        if params.enabled:
            # Claimed back, so a later takeover is reported again.
            self._auto_fix_reported.discard(f"superseded:{subscription.id}")
        await self._emit_subscriptions_updated()
        if params.enabled or params.archive_on_merge is not None:
            self.evaluate_cached_subscriptions()
        return SubscriptionsSetResponse(subscription=project_subscription(subscription))

    async def turn_off_subscription(self, params: SubscriptionsSetParams) -> None:
        # Also where auto-fix is no longer available: a dismissed PR must not
        # keep a subscription on. The caller tells clients.
        subscription = self._subscriptions.find(params.external_key)
        if subscription is None:
            return
        await self._apply_subscription(params, subscription.routing_key, by="user")

    async def _apply_subscription(
        self, params: SubscriptionsSetParams, routing_key: str, *, by: EnabledBy
    ) -> Subscription:
        # An unsaved replacement's source holds its claims until the first
        # save moves them, so the switch claims and releases as the source.
        carried_from = None if self._indexed() else self._carried_from
        try:
            async with self._subscriptions_lock:
                subscription = await apply_set(
                    self._subscriptions,
                    params,
                    session_id=carried_from or self.session_id,
                    routing_key=routing_key,
                    indexed=self._indexed() or carried_from is not None,
                    by=by,
                )
        except (SubscriptionStoreError, SubscriptionIndexError) as exc:
            raise SessionBackendError(
                ProtocolErrorCode.INTERNAL_ERROR, str(exc)
            ) from exc
        return subscription

    async def set_pr_auto_fix(self, args: SetPrAutoFixArgs) -> SetPrAutoFixResult:
        """The agent's ``set_pr_auto_fix`` call, approved by the user: the same
        change as the Desktop switch, on a pull request attached first when the
        session does not show it yet.
        """
        ref = await self._pull_request_ref(args.pull_request)
        # No card was shown for a pull request the call picked itself, so it
        # only turns auto-fix on for one the user opened.
        if (
            args.pull_request is None
            and args.enabled
            and not await asyncio.to_thread(
                authored_by_gh_account, pull_request_url(ref), self.cwd
            )
        ):
            raise PullRequestToolError(
                f"{pull_request_url(ref)} was not opened by the user: pass it "
                "as pull_request, so the user can approve auto-fix on it"
            )
        artifact, attached = await self._attached_pull_request(
            ref, attach_missing=args.enabled
        )
        snapshot = await self._read_snapshot(artifact) if args.enabled else None
        if args.enabled and artifact.external_key not in await self._auto_fixable():
            raise PullRequestToolError(
                await self._not_auto_fixable_message(artifact, snapshot)
            )
        try:
            response = await self._set_subscription(
                SubscriptionsSetParams(
                    session_id=self.session_id,
                    external_key=artifact.external_key,
                    enabled=args.enabled,
                ),
                by="agent",
            )
        except SessionBackendError as exc:
            raise PullRequestToolError(str(exc)) from exc
        subscription = response.subscription
        if snapshot is not None:
            # This result tells the agent where to move, so no turn asks it.
            # Auto-fix is on already: a failed pause is left to the next read.
            try:
                paused = await self._pause_off_checkout(
                    artifact.external_key, snapshot, told=True
                )
            except (SubscriptionStoreError, SubscriptionIndexError):
                logger.warning(
                    "Could not pause PR auto-fix off its checkout, "
                    "session_id=%s pull_request=%s",
                    self.session_id,
                    artifact.external_key,
                    exc_info=True,
                )
                paused = None
            subscription = project_subscription(paused) if paused else subscription
        if not args.enabled:
            # Turning off only releases a claim this session holds: the session
            # that holds it keeps auto-fixing, and no card warned the user.
            owner = await subscription_index().owner(artifact.external_key)
            if owner is not None and owner != self.session_id:
                raise PullRequestToolError(
                    f"Auto-fix for {artifact.external_url} is held by another "
                    "session, which keeps auto-fixing it: tell the user to turn it "
                    "off in that session, or to turn it on here first to take it "
                    "over."
                )
        return SetPrAutoFixResult(
            pull_request=artifact.external_key,
            url=artifact.external_url,
            enabled=subscription.enabled,
            state=subscription.state,
            pause_reason=subscription.pause_reason,
            attached=attached,
            message=await self._pr_auto_fix_message(artifact, subscription, snapshot),
        )

    async def _default_pull_request(self) -> GitHubPullRequestRef:
        cache = pull_request_cache()
        shown: list[GitHubPullRequestRef] = []
        for key, details in self._artifact_service.watched():
            if (
                not isinstance(details, GitHubPullRequestDetails)
                or details.repo_host != "github.com"
                or details.pull_request_number is None
            ):
                continue
            # The stored state is the one at attach time; the cache has the last read.
            cached = cache.get(key)
            state = details.state if cached is None else cached.snapshot.state
            if state in {"open", "draft"}:
                shown.append(
                    GitHubPullRequestRef(
                        details.repo_owner,
                        details.repo_name,
                        details.pull_request_number,
                    )
                )
        if len(shown) == 1:
            return shown[0]
        try:
            return await asyncio.to_thread(checkout_pull_request, self.cwd)
        except PullRequestToolError as exc:
            listed = ", ".join(pull_request_url(ref) for ref in shown)
            shows = (
                f"{len(shown)} open pull requests ({listed})"
                if shown
                else "no open pull request"
            )
            raise PullRequestToolError(
                f"Pass the pull request: this session shows {shows}, and {exc}"
            ) from exc

    async def set_pr_archive_on_merge(
        self, args: SetPrArchiveOnMergeArgs
    ) -> SetPrArchiveOnMergeResult:
        ref = await self._pull_request_ref(
            args.pull_request,
            default=None if args.enabled else self._archiving_pull_request,
        )
        artifact, attached = await self._attached_pull_request(
            ref, attach_missing=args.enabled
        )
        url = artifact.external_url
        if args.enabled and not self._archives_on_merge(artifact.external_key):
            snapshot = await self._read_snapshot(artifact)
            if snapshot is None:
                raise PullRequestToolError(
                    f"Could not read {url} from GitHub, so archive after merge "
                    "stays off: try again."
                )
            if snapshot.state in {"merged", "closed"}:
                raise PullRequestToolError(
                    f"{url} is already {snapshot.state}, so there is no merge "
                    "to wait for: tell the user."
                )
        try:
            response = await self.set_subscription(
                SubscriptionsSetParams(
                    session_id=self.session_id,
                    external_key=artifact.external_key,
                    archive_on_merge=args.enabled,
                ),
                by="agent",
            )
        except SessionBackendError as exc:
            raise PullRequestToolError(str(exc)) from exc
        archive_on_merge = response.subscription.archive_on_merge
        return SetPrArchiveOnMergeResult(
            pull_request=artifact.external_key,
            url=url,
            archive_on_merge=archive_on_merge,
            attached=attached,
            message=(
                f"This session archives itself once every pull request with "
                f"archive after merge on, {url} included, has merged and it is "
                "not working. One closed without merging keeps the session."
                if archive_on_merge
                else f"This session no longer archives itself when {url} merges."
            ),
        )

    async def set_pr_auto_merge(self, args: SetPrAutoMergeArgs) -> SetPrAutoMergeResult:
        ref = await self._pull_request_ref(args.pull_request)
        artifact, attached = await self._attached_pull_request(ref, attach_missing=True)
        url = artifact.external_url
        try:
            public = await set_auto_merge(artifact, enabled=args.enabled)
        except AutoMergeError as exc:
            raise PullRequestToolError(
                f"GitHub did not turn auto-merge {'on' if args.enabled else 'off'} "
                f"for {url}: {exc}"
            ) from exc
        details = public.details
        enabled = details is not None and details.is_auto_merge_enabled is True
        if enabled != args.enabled:
            message = (
                f"GitHub reports auto-merge {'on' if enabled else 'off'} for "
                f"{url}: tell the user."
            )
        elif enabled:
            message = (
                f"Auto-merge is on for {url}: GitHub merges it with the "
                "repository's default merge method once its required reviews and "
                "checks pass."
            )
        else:
            message = f"Auto-merge is off for {url}."
        return SetPrAutoMergeResult(
            pull_request=artifact.external_key,
            url=url,
            enabled=enabled,
            attached=attached,
            message=message,
        )

    def _archives_on_merge(self, external_key: str) -> bool:
        subscription = self._subscriptions.find(external_key)
        return subscription is not None and archive_waiting(subscription)

    async def _archiving_pull_request(self) -> GitHubPullRequestRef:
        checked = [
            GitHubPullRequestRef(
                details.repo_owner, details.repo_name, details.pull_request_number
            )
            for key, details in self._artifact_service.watched()
            if isinstance(details, GitHubPullRequestDetails)
            and details.repo_host == "github.com"
            and details.pull_request_number is not None
            and self._archives_on_merge(key)
        ]
        if len(checked) == 1:
            return checked[0]
        if not checked:
            raise PullRequestToolError(
                "Archive after merge is not on for any github.com pull request "
                "of this session"
            )
        listed = ", ".join(pull_request_url(ref) for ref in checked)
        raise PullRequestToolError(
            f"Archive after merge is on for {listed}: pass the one to turn off, "
            "or turn it off for each"
        )

    async def _pull_request_ref(
        self,
        pull_request: str | None,
        *,
        default: Callable[[], Awaitable[GitHubPullRequestRef]] | None = None,
    ) -> GitHubPullRequestRef:
        if not self.subscriptions_available():
            raise PullRequestToolError(
                "PR automations are not available here: they need a local Vibe "
                "Desktop session, with PR monitoring on and PR auto-fix enabled "
                "for this account"
            )
        if pull_request is None:
            return await (default or self._default_pull_request)()
        reference = parse_pull_request_reference(pull_request)
        return await asyncio.to_thread(github_reference, reference, self.cwd)

    async def attach_pull_request(
        self, args: AttachPullRequestArgs
    ) -> AttachPullRequestResult:
        self._check_pull_request_list()
        reference = parse_pull_request_reference(args.pull_request)
        ref = await asyncio.to_thread(github_reference, reference, self.cwd)
        artifact, attached = await self._attached_pull_request(
            ref, attach_missing=True, source="agent_attached"
        )
        url = artifact.external_url
        return AttachPullRequestResult(
            pull_request=artifact.external_key,
            url=url,
            attached=attached,
            message=(
                f"{url} is now in this session's pull requests."
                if attached
                else f"This session already shows {url}."
            ),
        )

    async def detach_pull_request(
        self, args: DetachPullRequestArgs
    ) -> DetachPullRequestResult:
        self._check_pull_request_list()
        artifact = self._listed_pull_request(args.pull_request)
        url = artifact.external_url
        authored = await asyncio.to_thread(gh_account_authorship, url, self.cwd)
        try:
            await self.dismiss_artifact(
                artifact, github_auto_merge=authored is not False
            )
        except RequestFailure as exc:
            raise PullRequestToolError(
                f"GitHub did not turn auto-merge off for {url}, so it stays in "
                f"this session's pull requests: {exc}"
            ) from exc
        except SessionBackendError as exc:
            raise PullRequestToolError(str(exc)) from exc
        message = f"{url} is no longer in this session's pull requests"
        return DetachPullRequestResult(
            pull_request=artifact.external_key,
            url=url,
            message=(
                f"{message}, and its automations are off."
                if authored is not False
                else f"{message}, and this session's automations for it are off. "
                "Auto-merge on GitHub, if on, stays as it is: you did not open it."
            ),
        )

    def _listed_pull_request(self, pull_request: str) -> SessionArtifact:
        reference = parse_pull_request_reference(pull_request)
        if reference.host not in {None, "github.com"}:
            raise PullRequestToolError(
                f"Only github.com pull requests are supported, not {reference.host}"
            )
        matches = self._artifact_service.find_github_pull_requests(
            reference.number, owner=reference.owner, repo=reference.repo
        )
        merge_requests = (
            self._artifact_service.find_gitlab_merge_requests(reference.number)
            if reference.owner is None
            else []
        )
        if not matches and merge_requests:
            raise PullRequestToolError(
                f"{merge_requests[0].external_url} is a GitLab merge request: "
                "only GitHub pull requests are supported"
            )
        if not matches:
            raise PullRequestToolError(
                f"This session does not show {pull_request.strip()}"
            )
        if len(matches) + len(merge_requests) > 1:
            listed = ", ".join(
                artifact.external_url for artifact in [*matches, *merge_requests]
            )
            raise PullRequestToolError(
                f"This session shows {listed}: pass the URL of the one to remove"
            )
        return matches[0]

    async def _attached_pull_request(
        self,
        ref: GitHubPullRequestRef,
        *,
        attach_missing: bool,
        source: Literal["attached", "agent_attached"] = "attached",
    ) -> tuple[SessionArtifact, bool]:
        try:
            (
                artifact,
                attached,
            ) = await self._artifact_service.attach_github_pull_request(
                ref, attach_missing=attach_missing, source=source
            )
        except PullRequestAttachError as exc:
            raise PullRequestToolError(str(exc)) from exc
        if attached:
            await self._emit_artifact_created(artifact)
            self.watch_pull_requests()
        return artifact, attached

    async def _read_snapshot(
        self, artifact: SessionArtifact
    ) -> PullRequestSnapshot | None:
        """The pull request's last read, read now when it does not name the
        repository its branch lives in yet: auto-fix is offered only on that.
        """
        cache = pull_request_cache()
        cached = cache.get(artifact.external_key)
        if cached is not None and cached.snapshot.source_repository is not None:
            return cached.snapshot
        if artifact.details is not None:
            try:
                await cache.read_now(artifact.external_key, artifact.details)
            except Exception:
                logger.debug(
                    "Could not read the pull request before turning auto-fix on",
                    extra={"session_id": self.session_id},
                    exc_info=True,
                )
            cached = cache.get(artifact.external_key)
        return cached.snapshot if cached is not None else None

    async def _not_auto_fixable_message(
        self, artifact: SessionArtifact, snapshot: PullRequestSnapshot | None
    ) -> str:
        url = artifact.external_url
        if snapshot is None or snapshot.source_repository is None:
            return (
                f"Could not read {url} from GitHub, so auto-fix stays off: try again."
            )
        # A worktree shares this checkout's remotes, so `enter_worktree` would
        # push the branch to the same wrong place.
        branch, repository = snapshot.source_branch, snapshot.source_repository
        return (
            f"Auto-fix cannot be turned on for {url}: this checkout does not push "
            f"`{branch}` to {repository}. {_fork_advice(branch, repository)}"
        )

    async def _pr_auto_fix_message(
        self,
        artifact: SessionArtifact,
        subscription: PublicSubscription,
        snapshot: PullRequestSnapshot | None,
    ) -> str:
        url = artifact.external_url
        if not subscription.enabled:
            return f"Auto-fix is off for {url}."
        if (
            subscription.state != "active"
            and subscription.pause_reason != "checkout_mismatch"
        ):
            return (
                f"Auto-fix is on for {url} but paused "
                f"({subscription.pause_reason}): tell the user."
            )
        if snapshot is not None and await self._checkout_matches(snapshot):
            return (
                f"Auto-fix is on for {url}: this session wakes on its own when its "
                "checks fail, it conflicts with its base branch, or a trusted "
                "reviewer comments. A problem it already has is handled after this "
                "turn."
            )
        branch = snapshot.source_branch if snapshot is not None else ""
        repository = snapshot.source_repository if snapshot is not None else None
        advice = (
            await asyncio.to_thread(
                _move_advice, self.cwd, branch, repository, self._worktree_trust_store
            )
            if branch
            else "Tell the user."
        )
        return (
            f"Auto-fix is on for {url}, but it acts only while this session's "
            f"checkout is on {branch or 'the pull request branch'} of "
            f"{repository or 'the pull request repository'} with no "
            f"uncommitted changes, which it is not now. {advice}"
        )

    async def persist_subscriptions_after_promotion(
        self, *, was_ephemeral: bool
    ) -> None:
        """A session saved by its first turn saves its subscriptions too, and
        claims the PRs auto-fix was turned on for meanwhile that no other
        session claimed since.
        """
        if (
            not was_ephemeral
            or not self._indexed()
            or not self._subscriptions.snapshot()
        ):
            return
        try:
            await self._subscriptions.persist()
        except SubscriptionStoreError:
            logger.warning("Could not save the session's subscriptions", exc_info=True)
            return
        if self._carried_from is not None:
            # Saved now, the /clear replacement waits for the merge in place
            # of its source. Until then the source kept the switch, for the
            # replacement may be closed unsaved.
            try:
                await clear_archive_on_merge_at(
                    self._subscriptions_path(self._carried_from)
                )
            except SubscriptionStoreError:
                logger.warning(
                    "Could not hand archive-on-merge over, session_id=%s",
                    self.session_id,
                    exc_info=True,
                )
        index = subscription_index()
        try:
            if self._carried_from is not None:
                # Only the PRs auto-fix is still on for: the source lets go of
                # the ones the user turned off here.
                await index.transfer(
                    self._carried_from,
                    self.session_id,
                    only=frozenset(
                        item.external_key
                        for item in self._subscriptions.snapshot()
                        if item.enabled
                    ),
                )
                self._carried_from = None
            dropped_defaults = False
            for subscription in self._subscriptions.snapshot():
                if not subscription.enabled:
                    continue
                by_default = subscription.enabled_by == "default"
                claimed = await index.claim_unowned(
                    self.session_id,
                    subscription.external_key,
                    archived_owner_counts=by_default,
                )
                if by_default and not claimed:
                    await self._subscriptions.set_enabled(
                        subscription.id, False, by="default"
                    )
                    if (
                        subscription.archive_on_merge is not None
                        and subscription.archive_on_merge.by_default
                    ):
                        await self._subscriptions.set_archive_on_merge(
                            subscription.id, False
                        )
                    dropped_defaults = True
            await self._publish_to_index()
            if dropped_defaults:
                await self._emit_subscriptions_updated()
        except (SubscriptionIndexError, SubscriptionStoreError):
            # The turn already runs: it must not fail on who owns the PRs.
            logger.warning(
                "Could not claim PR auto-fix on first save, session_id=%s",
                self.session_id,
                exc_info=True,
            )

    # --- Defaults for new pull requests --------------------------------------

    async def mark_defaults_pending(self, artifacts: Sequence[SessionArtifact]) -> None:
        config = self._subscriptions_config()
        if (
            not (
                config.pr_auto_fix_new_prs
                or config.pr_auto_merge_new_prs
                or config.pr_archive_on_merge_new_prs
            )
            or not self.subscriptions_available()
            or self._archived()
        ):
            return
        routing_keys = dict(self._pull_request_keys())
        opened = [
            (artifact, routing_key, how)
            for artifact in artifacts
            if (routing_key := routing_keys.get(artifact.external_key)) is not None
            and (how := self._artifact_service.opened_by_session(artifact.external_key))
            is not None
        ]
        if not opened or not await asyncio.to_thread(
            _in_linked_worktree, self.cwd, self._worktree_trust_store
        ):
            return
        for artifact, routing_key, how in opened:
            authorship = await asyncio.to_thread(
                gh_account_authorship, artifact.external_url, self.cwd
            )
            if authorship is False or (how == "continued" and authorship is None):
                continue
            created_since = (
                _created_since(artifact.discovered_at) if how == "created" else None
            )
            async with self._subscriptions_lock:
                if self._subscriptions.find(artifact.external_key) is not None:
                    continue
                await self._subscriptions.upsert(
                    _new_subscription(artifact.external_key, routing_key).model_copy(
                        update={
                            "enabled": False,
                            "default_pending": True,
                            "auto_merge_default_pending": config.pr_auto_merge_new_prs,
                            "default_created_since": created_since,
                        }
                    )
                )

    async def _apply_defaults(self, entry: CachedPullRequest) -> None:
        external_key, snapshot = entry.external_key, entry.snapshot
        async with self._subscriptions_lock:
            subscription = self._subscriptions.find(external_key)
            if subscription is None or not self._acts():
                return
            takes = (
                await self._settle_defaults(entry, subscription)
                if subscription.default_pending
                else True
            )
            if takes is None:
                return
            asks_github = (
                subscription.auto_merge_default_pending
                and await self._auto_merge_default_asks_github(
                    entry, subscription, takes=takes
                )
            )
            current = self._subscriptions.find(external_key)
            enabled = current is not None and current.enabled
        if asks_github:
            try:
                if await self._github_answered_auto_merge_default(external_key):
                    async with self._subscriptions_lock:
                        await self._settle_auto_merge_default(external_key)
            finally:
                self._auto_merge_default_asking.discard(external_key)
        await self._emit_subscriptions_updated()
        if enabled:
            await self._evaluate_subscription(external_key, snapshot)

    async def _settle_defaults(
        self, entry: CachedPullRequest, subscription: Subscription
    ) -> bool | None:
        external_key = entry.external_key
        takes = await self._takes_defaults(entry, subscription)
        if takes is None:
            return None
        try:
            if takes:
                await self._apply_default_settings(subscription)
            if self._default_pending(external_key):
                await self._subscriptions.settle_default(subscription.id)
        except (SubscriptionStoreError, SubscriptionIndexError):
            logger.warning(
                "Could not apply PR defaults, session_id=%s pull_request=%s",
                self.session_id,
                external_key,
                exc_info=True,
            )
        if not self._default_pending(external_key):
            await settle_default_in_index(external_key)
        return takes

    def _default_pending(self, external_key: str) -> bool:
        subscription = self._subscriptions.find(external_key)
        return subscription is not None and subscription.default_pending

    async def _takes_defaults(
        self, entry: CachedPullRequest, subscription: Subscription
    ) -> bool | None:
        external_key, snapshot = entry.external_key, entry.snapshot
        if (
            snapshot.state in {"merged", "closed"}
            or not _created_in_window(snapshot, subscription)
            or external_key not in dict(self._pull_request_keys())
            or await subscription_index().default_settled(external_key)
        ):
            return False
        return await self._may_take_a_default(entry)

    async def _may_take_a_default(self, entry: CachedPullRequest) -> bool | None:
        external_key, snapshot = entry.external_key, entry.snapshot
        if snapshot.source_repository is None:
            return False if entry.head_repository_read else None
        pushed = await self._pushes_branch_here(snapshot)
        if not pushed:
            return pushed
        holder = await subscription_index().holder(external_key)
        return holder is None or self._owns(holder)

    async def _auto_merge_default_asks_github(
        self, entry: CachedPullRequest, subscription: Subscription, *, takes: bool
    ) -> bool:
        snapshot = entry.snapshot
        if entry.external_key in self._auto_merge_default_asking:
            return False
        wanted = takes and self._subscriptions_config().pr_auto_merge_new_prs
        if wanted and snapshot.state == "draft":
            return False
        eligible = (
            wanted
            and snapshot.state == "open"
            and _created_in_window(snapshot, subscription)
            and entry.external_key in dict(self._pull_request_keys())
            and await self._may_take_a_default(entry)
        )
        if eligible is None:
            return False
        if eligible and snapshot.is_auto_merge_enabled is not True:
            self._auto_merge_default_asking.add(entry.external_key)
            return True
        await self._settle_auto_merge_default(entry.external_key)
        return False

    async def _settle_auto_merge_default(self, external_key: str) -> None:
        subscription = self._subscriptions.find(external_key)
        if subscription is None or not subscription.auto_merge_default_pending:
            return
        try:
            await self._subscriptions.settle_auto_merge_default(subscription.id)
        except SubscriptionStoreError:
            logger.warning(
                "Could not settle the auto-merge default, session_id=%s pull_request=%s",
                self.session_id,
                external_key,
                exc_info=True,
            )

    async def _github_answered_auto_merge_default(self, external_key: str) -> bool:
        artifact = next(
            (
                item
                for item in self._artifact_service.list_artifacts()
                if item.external_key == external_key
            ),
            None,
        )
        if artifact is None:
            return True
        try:
            await set_auto_merge(artifact, enabled=True)
        except AutoMergeError as exc:
            logger.info(
                "GitHub did not turn auto-merge on by default",
                extra={"external_key": external_key, "reason": str(exc)},
            )
            return exc.refused
        return True

    async def _pushes_branch_here(self, snapshot: PullRequestSnapshot) -> bool | None:
        return await asyncio.to_thread(
            _pushes_branch, snapshot, self.cwd, self._worktree_trust_store
        )

    async def _apply_default_settings(self, subscription: Subscription) -> None:
        config = self._subscriptions_config()
        carried_from = None if self._indexed() else self._carried_from
        session_id = carried_from or self.session_id
        indexed = self._indexed() or carried_from is not None
        if config.pr_auto_fix_new_prs and not await apply_default_enabled(
            self._subscriptions,
            session_id=session_id,
            subscription=subscription,
            indexed=indexed,
        ):
            return
        if config.pr_archive_on_merge_new_prs:
            await apply_archive_on_merge(
                self._subscriptions,
                session_id=session_id,
                external_key=subscription.external_key,
                routing_key=subscription.routing_key,
                checked=True,
                indexed=indexed,
                by_default=True,
            )

    # --- Delivery ------------------------------------------------------------

    async def _evaluate_subscription(
        self,
        external_key: str,
        snapshot: PullRequestSnapshot,
        *,
        replayed: bool = False,
    ) -> None:
        async with self._subscriptions_lock:
            try:
                changed = await self._deliver_events(
                    external_key, snapshot, replayed=replayed
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                # The log file keeps only the message: the ids go in it.
                logger.warning(
                    "Subscription delivery failed, session_id=%s pull_request=%s",
                    self.session_id,
                    external_key,
                    exc_info=True,
                )
                return
        if changed:
            await self._emit_subscriptions_updated()

    async def _evaluate_archive(
        self, external_key: str, state: Literal["merged", "closed"]
    ) -> None:
        async with self._subscriptions_lock:
            subscription = self._subscriptions.find(external_key)
            checked = subscription.archive_on_merge if subscription else None
            if subscription is None or checked is None or not self._acts():
                return
            changed = checked.pull_request_state != state
            if changed:
                await self._subscriptions.record_pull_request_state(
                    subscription.id, state
                )
        if changed:
            await self._publish_to_index()
            await self._emit_subscriptions_updated()
        await self._recheck_archive()

    async def _recheck_archive(self) -> None:
        async with self._subscriptions_lock:
            # A source reopened while its /clear replacement is unsaved: the
            # replacement waits for the merge.
            if (
                self._archiving_after_merge
                or not self._acts()
                or self._carried_elsewhere()
                or not archive_due(self._subscriptions.snapshot())
            ):
                return
            self._archiving_after_merge = True
        try:
            # A busy session waits: the end of its turn checks again. An
            # archive keeps the worktree in a snapshot, so changes in it do
            # not hold the session.
            if await self._stays_after_merge():
                return
            # A /clear source reopened after its replacement was saved: the
            # replacement took the switch over, this copy is stale.
            if await self._cleared_into_saved_session():
                await self.give_up_archive_on_merge()
                return
            async with self._subscriptions_lock:
                # A /clear that started during the wait.
                if self._carried_elsewhere() or not archive_due(
                    self._subscriptions.snapshot()
                ):
                    return
            archived = await self._archive_after_merge()
        finally:
            self._archiving_after_merge = False
        if archived:
            await self._emit_subscriptions_updated(archived_after_merge=True)

    async def _deliver_events(
        self,
        external_key: str,
        snapshot: PullRequestSnapshot,
        *,
        replayed: bool = False,
    ) -> bool:
        """Deliver the subscription's new events; returns whether the
        subscription may show differently.
        """
        read = _PullRequestRead(self, snapshot, replayed=replayed)
        had_events = await self._wake_entry.notify(read, external_key, "wake")
        return read.changed or had_events

    async def _pause_for_checkout(
        self,
        subscription: Subscription,
        snapshot: PullRequestSnapshot,
        *,
        told: bool = False,
    ) -> Subscription | None:
        paused = await self._subscriptions.pause(
            subscription.id, "checkout_mismatch", checkout_asked=told
        )
        self._session_telemetry.record_auto_fix_paused(
            subscription_id=subscription.id, pause_reason="checkout_mismatch"
        )
        await self._publish_to_index()
        if paused is not None:
            await self._ask_for_checkout(paused, snapshot)
        return paused

    async def _pause_off_checkout(
        self, external_key: str, snapshot: PullRequestSnapshot, *, told: bool = False
    ) -> Subscription | None:
        async with self._subscriptions_lock:
            subscription = self._deliverable(external_key)
            if subscription is None or await self._checkout_matches(snapshot):
                return None
            if subscription.state == "active":
                paused = await self._pause_for_checkout(
                    subscription, snapshot, told=told
                )
            elif told:
                paused = await self._subscriptions.mark_checkout_asked(subscription.id)
            else:
                return None
        await self._emit_subscriptions_updated()
        return paused

    async def _ask_for_checkout(
        self, subscription: Subscription, snapshot: PullRequestSnapshot
    ) -> None:
        # Once per pause, kept on disk: a reload must not ask again a user who
        # said no. A session busy or out of wake-ups now is asked on a later read.
        if subscription.checkout_asked:
            return
        try:
            owner = await subscription_index().owner(subscription.external_key)
            turns = await self._wake_entry.wake_turns()
            if (
                not self._owns(owner)
                or _held_back(subscription.stalled_wakes, turns) is not None
            ):
                return
            await self._prepare_subscription_turn()
            if await self._checkout_matches(snapshot):
                return
            advice = await asyncio.to_thread(
                partial(
                    _move_advice,
                    self.cwd,
                    snapshot.source_branch,
                    snapshot.source_repository,
                    self._worktree_trust_store,
                    moves_itself=True,
                )
            )
            finish = await self._start_subscription_turn(
                _checkout_turn(self.session_id, subscription, snapshot, advice)
            )
            if finish is None:
                return
            self._session_telemetry.record_auto_fix_triggered(
                subscription_id=subscription.id,
                event_kinds=[_CHECKOUT_MISMATCH_KIND],
                nb_events=0,
            )
            # A cancel lands in finish(), which gives the turn back unasked.
            try:
                await finish()
            except Exception:
                await asyncio.shield(
                    self._subscriptions.mark_checkout_asked(subscription.id)
                )
                raise
            await asyncio.shield(
                self._subscriptions.mark_checkout_asked(subscription.id)
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Checkout ask failed, session_id=%s pull_request=%s",
                self.session_id,
                subscription.external_key,
                exc_info=True,
            )

    async def _checkout_matches(self, snapshot: PullRequestSnapshot) -> bool:
        return await asyncio.to_thread(
            _checkout_matches, self.cwd, snapshot, self._worktree_trust_store
        )

    def _acts(self) -> bool:
        return (
            not self._closed and not self._archived() and self.subscriptions_available()
        )

    def _deliverable(self, external_key: str) -> Subscription | None:
        if not self._acts():
            return None
        subscription = self._subscriptions.find(external_key)
        if subscription is None or not subscription.is_evaluated:
            return None
        return subscription

    async def _new_trusted_events(
        self,
        subscription: Subscription,
        snapshot: PullRequestSnapshot,
        live: Callable[[str], bool],
    ) -> tuple[Subscription, list[SubscriptionEvent]]:
        """The events not handled yet that may wake the session; untrusted
        ones are recorded as skipped on the way.
        """
        trusted: list[SubscriptionEvent] = []
        unreported: list[tuple[SubscriptionEvent, GuardVerdict]] = []
        for event in _SOURCE.events(subscription, snapshot):
            if event.dedupe_key in subscription.ledger:
                continue
            verdict = evaluate_guards(_SOURCE.guards(event.kind), subscription, event)
            if _detected_key(subscription, event) not in self._auto_fix_reported:
                unreported.append((event, verdict))
            if verdict != "skip_untrusted":
                trusted.append(event)
                continue
            subscription = (
                await self._subscriptions.record(
                    subscription.id, event.dedupe_key, "skipped_untrusted", live=live
                )
                or subscription
            )
        await self._report_detected(subscription, unreported)
        return subscription, trusted

    async def _report_detected(
        self,
        subscription: Subscription,
        detected: Sequence[tuple[SubscriptionEvent, GuardVerdict]],
    ) -> None:
        if not detected:
            return
        # A session another one took the PR from still reads its events;
        # only the owner's count, or each would be seen twice.
        if not self._owns(await subscription_index().owner(subscription.external_key)):
            return
        self._auto_fix_reported.discard(f"superseded:{subscription.id}")
        self._record_detected(subscription, detected)

    def _record_detected(
        self,
        subscription: Subscription,
        detected: Sequence[tuple[SubscriptionEvent, GuardVerdict]],
    ) -> None:
        for event, verdict in detected:
            reported = _detected_key(subscription, event)
            if reported in self._auto_fix_reported:
                continue
            self._auto_fix_reported.add(reported)
            # Hashed: the key holds check names, which the repository chooses.
            key_hash = hashlib.sha256(event.dedupe_key.encode()).hexdigest()[:16]
            self._session_telemetry.record_auto_fix_detected(
                subscription_id=subscription.id,
                event_kind=event.kind,
                event_key_hash=key_hash,
                verdict=verdict,
            )

    async def _apply_budget(self) -> None:
        """Pause the subscriptions whose wake-ups stalled or ran too long since
        the user last wrote, and resume them once the user wrote again, with
        their stalls forgotten. Callers hold ``_subscriptions_lock``.
        """
        counted = [
            item
            for item in self._subscriptions.snapshot()
            if item.enabled
            and (
                item.state == "active"
                or item.pause_reason == "budget_exhausted"
                or item.stalled_wakes
            )
        ]
        if not counted:
            return
        turns = await self._wake_entry.wake_turns()
        changed = False
        for item in counted:
            if turns == 0 and item.stalled_wakes:
                item = await self._subscriptions.clear_stalled_wakes(item.id) or item
            held_back = _held_back(item.stalled_wakes, turns)
            if held_back is not None and item.state == "active":
                await self._pause_for_budget(item, item.stalled_wakes, held_back)
                changed = True
            elif held_back is None and item.pause_reason == "budget_exhausted":
                await self._subscriptions.resume(item.id)
                changed = True
        if changed:
            await self._publish_to_index()

    async def _pause_for_budget(
        self,
        subscription: Subscription,
        stalled_wakes: int,
        reason: Literal["stalled", "wake_limit"],
    ) -> None:
        await self._subscriptions.pause_for_budget(subscription.id, stalled_wakes)
        self._session_telemetry.record_auto_fix_paused(
            subscription_id=subscription.id, pause_reason=reason
        )

    async def _projected_subscriptions(self) -> list[PublicSubscription]:
        subscriptions = self._subscriptions.snapshot()
        if (not self._indexed() and self._carried_from is None) or not any(
            item.enabled for item in subscriptions
        ):
            return [project_subscription(item) for item in subscriptions]
        owners = await subscription_index().owners()
        return [
            project_subscription(item, owned=self._owns(owners.get(item.external_key)))
            for item in subscriptions
        ]

    def _owns(self, owner: str | None) -> bool:
        if owner is None:
            return False
        if owner == self._carried_from:
            return True
        # An open, unsaved /clear replacement delivers for this session.
        return owner == self.session_id and not self._carried_elsewhere()

    @property
    def carried_from(self) -> str | None:
        return self._carried_from

    def _subscriptions_path(self, session_id: str) -> Path:
        return Path(self._storage_root) / "unified" / session_id / SUBSCRIPTIONS_FILE

    def _indexed(self) -> bool:
        return not self._archived() and self._persists_to_disk()

    async def _publish_to_index(self) -> None:
        if not self._indexed():
            return
        index = subscription_index()
        await index.update(self.session_id, self._subscriptions.snapshot())
        await publish_subscribed_keys(index)

    async def _emit_subscriptions_updated(
        self, *, archived_after_merge: bool = False
    ) -> None:
        if self._services is None:
            return
        available = self.subscriptions_available()
        subscriptions = await self._projected_subscriptions()
        auto_fixable = await self._auto_fixable()
        # Derived pauses are recomputed on every check: tell clients only what
        # changed.
        update = (available, subscriptions, auto_fixable)
        if not archived_after_merge and update == self._last_subscriptions_update:
            return
        self._last_subscriptions_update = update
        await self._services.notify(
            "subscriptions/updated",
            SubscriptionsUpdatedParams(
                event_id=0,  # the server re-sequences notifications
                session_id=self.session_id,
                emitted_at=now_ms(),
                available=available,
                subscriptions=subscriptions,
                archived_after_merge=archived_after_merge,
                auto_fixable=auto_fixable,
            ),
        )

    # --- Helpers -------------------------------------------------------------

    async def _auto_fixable(self) -> list[str]:
        return await auto_fixable_keys(
            self._artifact_service.watched(), self.cwd, self._worktree_trust_store
        )

    def _pull_request_keys(self) -> list[tuple[str, str]]:
        return list(pull_request_routing_keys(self._artifact_service.watched()).items())

    def _spawn_subscription_task(self, work: Coroutine[object, object, object]) -> None:
        task = asyncio.create_task(logged(work, self.session_id))
        self._subscription_tasks.add(task)
        task.add_done_callback(self._subscription_tasks.discard)


class _PullRequestRead:
    """One read of a subscribed PR, as a source of the session's wake entry.
    Auto-fix's budget lives here: a PR pauses once its wake-ups stop solving
    what they handled, or once the session ran too many since the user wrote.
    """

    def __init__(
        self,
        adapter: SubscriptionsAdapter,
        snapshot: PullRequestSnapshot,
        *,
        replayed: bool,
    ) -> None:
        self._adapter = adapter
        self._snapshot = snapshot
        self._replayed = replayed
        self._subscription: Subscription | None = None
        self._stalled_wakes = 0
        # The read paused or resumed the subscription.
        self.changed = False

    def _live(self, key: str) -> bool:
        return _SOURCE.is_live(key, self._snapshot)

    def _held(self) -> Subscription:
        assert self._subscription is not None
        return self._subscription

    async def pending(self, key: str) -> list[SubscriptionEvent]:
        adapter = self._adapter
        subscription = adapter._deliverable(key)
        if subscription is None:
            return []
        # Checked before the events: the pause lifts once the checkout is back,
        # whether or not a new event came since.
        lifted = False
        if subscription.pause_reason == "checkout_mismatch":
            if not await adapter._checkout_matches(self._snapshot):
                await adapter._ask_for_checkout(subscription, self._snapshot)
                return []
            subscription = (
                await adapter._subscriptions.resume(subscription.id) or subscription
            )
            await adapter._publish_to_index()
            lifted = self.changed = True
        # Read before the events are recorded: recording prunes the ledger.
        handled = last_delivered(subscription.ledger)
        subscription, trusted = await adapter._new_trusted_events(
            subscription, self._snapshot, self._live
        )
        self._subscription = subscription
        if not trusted:
            return []
        turns = await adapter._wake_entry.wake_turns()
        # A read during a turn predates what the turn does, and so does one
        # replayed from the cache once it ends: the wake-up is judged neither
        # stalled nor solved.
        progress = (
            None
            if self._replayed or adapter._session.active_turn_id is not None
            else wake_progress(handled, self._snapshot)
        )
        self._stalled_wakes = _stalled_wakes(
            subscription.stalled_wakes, turns, progress
        )
        held_back = _held_back(self._stalled_wakes, turns)
        if held_back is not None:
            # The events wait, unrecorded, for the user's next message.
            await adapter._pause_for_budget(
                subscription, self._stalled_wakes, held_back
            )
            await adapter._publish_to_index()
            self.changed = True
            return []
        if not lifted and not await adapter._checkout_matches(self._snapshot):
            await adapter._pause_for_checkout(subscription, self._snapshot)
            self.changed = True
            return []
        return trusted

    async def ready(self, key: str, batch: Sequence[SubscriptionEvent]) -> bool:
        adapter = self._adapter
        subscription = self._held()
        superseded = f"superseded:{subscription.id}"
        # Read, not locked: holding the machine-wide index while the turn
        # starts would stall every other process's index writes. A claim
        # moved meanwhile costs one more delivery here at most.
        if not adapter._owns(await subscription_index().owner(key)):
            # Turning auto-fix on in another session took the PR over;
            # this session's own file still has it on.
            if superseded not in adapter._auto_fix_reported:
                adapter._auto_fix_reported.add(superseded)
                adapter._session_telemetry.record_auto_fix_paused(
                    subscription_id=subscription.id, pause_reason="superseded"
                )
            return False
        if superseded in adapter._auto_fix_reported:
            adapter._auto_fix_reported.discard(superseded)
            # Read while another session had the PR, so not reported then.
            adapter._record_detected(
                subscription,
                [
                    (
                        event,
                        evaluate_guards(
                            _SOURCE.guards(event.kind), subscription, event
                        ),
                    )
                    for event in batch
                ],
            )
        # The wait can outlast a checkout of another branch.
        if not await adapter._checkout_matches(self._snapshot):
            await adapter._pause_for_checkout(subscription, self._snapshot)
            return False
        if self._stalled_wakes and await adapter._wake_entry.wake_turns() == 0:
            self._stalled_wakes = 0
        return True

    def message(self, event: SubscriptionEvent) -> str:
        return _SOURCE.message(event)

    def turn(self, key: str, batch: Sequence[SubscriptionEvent]) -> TurnStartParams:
        return _event_turn(self._adapter.session_id, self._held(), batch)

    def started(self, key: str, batch: Sequence[SubscriptionEvent]) -> None:
        self._adapter._session_telemetry.record_auto_fix_triggered(
            subscription_id=self._held().id,
            event_kinds=sorted({event.kind for event in batch}),
            nb_events=len(batch),
        )

    async def delivered(self, key: str, batch: Sequence[SubscriptionEvent]) -> None:
        await self._adapter._subscriptions.record_delivery(
            self._held().id,
            [event.dedupe_key for event in batch],
            stalled_wakes=self._stalled_wakes,
            live=self._live,
        )


def _stalled_wakes(previous: int, turns: int | None, progress: bool | None) -> int:
    if turns == 0 or progress:
        return 0
    return previous if progress is None else previous + 1


def _held_back(
    stalled_wakes: int, turns: int | None
) -> Literal["stalled", "wake_limit"] | None:
    """Why a PR's events wait for the user's next message, if they do.
    ``turns`` is ``None`` when no message of the user's is in reach.
    """
    if turns is None or turns >= MAX_WAKE_TURNS:
        return "wake_limit"
    if turns and stalled_wakes >= MAX_STALLED_WAKES:
        return "stalled"
    return None


async def clear_archive_on_merge_at(path: Path) -> None:
    store = SessionSubscriptions(path, persistent=lambda: True)
    await store.restore()
    await store.clear_archive_on_merge()


async def apply_enabled(
    store: SessionSubscriptions,
    *,
    session_id: str,
    external_key: str,
    routing_key: str,
    enabled: bool,
    indexed: bool,
    by: EnabledBy,
) -> Subscription:
    existing = await _found_or_new(store, external_key, routing_key)
    index = subscription_index()
    # The index first: a claim that fails leaves the choice unsaved rather
    # than saved for a PR this session does not own. A save that fails puts
    # the index back as it was.
    undo: Callable[[], Awaitable[None]] | None = None
    if not enabled:
        released = await index.release(session_id, external_key)
        undo = partial(index.undo_release, session_id, external_key, released)
    elif indexed:
        # One session per PR: the one the user last turned auto-fix on in.
        replaced = await index.claim(session_id, external_key)
        undo = partial(index.undo_claim, session_id, external_key, replaced)
    try:
        updated = await store.set_enabled(existing.id, enabled, by=by)
        if updated is None:
            raise SubscriptionStoreError(f"Subscription {existing.id} vanished")
    except SubscriptionStoreError:
        if undo is not None:
            await undo()
        raise
    if not indexed:
        return updated
    await index.update(session_id, store.snapshot())
    await publish_subscribed_keys(index)
    return updated


async def apply_default_enabled(
    store: SessionSubscriptions,
    *,
    session_id: str,
    subscription: Subscription,
    indexed: bool,
) -> bool:
    index = subscription_index()
    external_key = subscription.external_key
    if indexed and not await index.claim_unowned(
        session_id, external_key, archived_owner_counts=True
    ):
        return False
    try:
        updated = await store.set_enabled(subscription.id, True, by="default")
        if updated is None:
            raise SubscriptionStoreError(f"Subscription {subscription.id} vanished")
    except SubscriptionStoreError:
        if indexed:
            await index.release(session_id, external_key)
        raise
    if indexed:
        await index.update(session_id, store.snapshot())
        await publish_subscribed_keys(index)
    return True


async def apply_archive_on_merge(
    store: SessionSubscriptions,
    *,
    session_id: str,
    external_key: str,
    routing_key: str,
    checked: bool,
    indexed: bool,
    by_default: bool = False,
) -> Subscription:
    existing = await _found_or_new(store, external_key, routing_key)
    updated = await store.set_archive_on_merge(
        existing.id, checked, by_default=by_default
    )
    if updated is None:
        raise SubscriptionStoreError(f"Subscription {existing.id} vanished")
    if indexed:
        await subscription_index().update(session_id, store.snapshot())
    return updated


async def settle_default_in_index(external_key: str) -> None:
    try:
        await subscription_index().settle_default(external_key)
    except SubscriptionIndexError:
        logger.warning(
            "Could not record a settled PR default, pull_request=%s",
            external_key,
            exc_info=True,
        )


async def apply_set(
    store: SessionSubscriptions,
    params: SubscriptionsSetParams,
    *,
    session_id: str,
    routing_key: str,
    indexed: bool,
    by: EnabledBy,
) -> Subscription:
    found = store.find(params.external_key)
    pending = found is not None and found.default_pending
    subscription: Subscription | None = None
    if params.enabled is not None:
        subscription = await apply_enabled(
            store,
            session_id=session_id,
            external_key=params.external_key,
            routing_key=routing_key,
            enabled=params.enabled,
            indexed=indexed,
            by=by,
        )
    if params.archive_on_merge is not None:
        subscription = await apply_archive_on_merge(
            store,
            session_id=session_id,
            external_key=params.external_key,
            routing_key=routing_key,
            checked=params.archive_on_merge,
            indexed=indexed,
        )
    if subscription is None:
        raise SubscriptionStoreError("Nothing to set")
    if pending:
        if subscription.auto_merge_default_pending and await _default_settled_elsewhere(
            params.external_key
        ):
            subscription = (
                await store.settle_auto_merge_default(subscription.id) or subscription
            )
        await settle_default_in_index(params.external_key)
    return subscription


async def _default_settled_elsewhere(external_key: str) -> bool:
    try:
        return await subscription_index().default_settled(external_key)
    except SubscriptionIndexError:
        logger.warning(
            "Could not read the settled PR defaults, pull_request=%s",
            external_key,
            exc_info=True,
        )
        return True


async def _found_or_new(
    store: SessionSubscriptions, external_key: str, routing_key: str
) -> Subscription:
    return store.find(external_key) or await store.upsert(
        _new_subscription(external_key, routing_key).model_copy(
            update={"enabled": False}
        )
    )


def archived_session_error() -> SessionBackendError:
    # Archiving releases the session's PRs and nothing claims them while it
    # stays archived, so auto-fix turned on there could never deliver.
    return SessionBackendError(
        ProtocolErrorCode.INVALID_REQUEST,
        "Unarchive the session to turn on PR auto-fix.",
    )


def pull_request_routing_keys(
    watched: list[tuple[str, PullRequestDetails]],
) -> dict[str, str]:
    return {
        external_key: routing_key
        for external_key, details in watched
        if (routing_key := _routing_key(details)) is not None
    }


def _created_since(discovered_at: str) -> str:
    return (
        datetime.fromisoformat(discovered_at) - _CREATION_DETECTION_WINDOW
    ).isoformat()


def _created_in_window(
    snapshot: PullRequestSnapshot, subscription: Subscription
) -> bool:
    if subscription.default_created_since is None:
        return True
    if snapshot.created_at is None:
        return False
    return datetime.fromisoformat(snapshot.created_at) >= datetime.fromisoformat(
        subscription.default_created_since
    )


def _new_subscription(external_key: str, routing_key: str) -> Subscription:
    return Subscription(
        id=f"sub-{secrets.token_hex(8)}",
        source="github_pull_request",
        routing_key=routing_key,
        external_key=external_key,
    )


def _detected_key(subscription: Subscription, event: SubscriptionEvent) -> str:
    return f"detected:{subscription.id}:{event.dedupe_key}"


def _event_turn(
    session_id: str, subscription: Subscription, events: Sequence[SubscriptionEvent]
) -> TurnStartParams:
    return ContextTurnStartParams(
        session_id=session_id,
        message=[
            TextContentBlock(
                text="\n\n".join(_SOURCE.message(event) for event in events)
            )
        ],
        user_display_content=UserDisplayContent(
            version="1",
            host="vibe",
            content=[
                {
                    "type": SUBSCRIPTION_EVENT_DISPLAY_BLOCK,
                    "externalKey": subscription.external_key,
                    "eventKind": events[0].kind,
                }
            ],
        ),
    )


def _checkout_turn(
    session_id: str,
    subscription: Subscription,
    snapshot: PullRequestSnapshot,
    advice: str,
) -> TurnStartParams:
    url = f"https://{subscription.external_key}"
    text = "\n".join([
        f"Auto-fix for {url} is waiting for this checkout",
        f"Auto-fix is on for {url}, but it fixes the pull "
        f"request only from a checkout of `{snapshot.source_branch}` with no "
        "uncommitted changes, and this session's checkout is not one now. "
        "Get it there so auto-fix can run: do it yourself only when that "
        "leaves the user's work untouched, otherwise ask the user one "
        "question and wait for the answer. Fix nothing on the pull request "
        "in this turn: once the checkout is there, auto-fix resumes on its "
        "own and brings what it found.",
        "",
        advice,
    ])
    return ContextTurnStartParams(
        session_id=session_id,
        message=[TextContentBlock(text=text)],
        user_display_content=UserDisplayContent(
            version="1",
            host="vibe",
            content=[
                {
                    "type": SUBSCRIPTION_EVENT_DISPLAY_BLOCK,
                    "externalKey": subscription.external_key,
                    "eventKind": _CHECKOUT_MISMATCH_KIND,
                }
            ],
        ),
    )


async def logged(
    work: Coroutine[object, object, object],
    session_id: str,
    external_key: str | None = None,
) -> None:
    try:
        await work
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning(
            "Subscription task failed, session_id=%s pull_request=%s",
            session_id,
            external_key,
            exc_info=True,
        )
