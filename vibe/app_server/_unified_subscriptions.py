"""PR auto-fix for a loaded Unified session in Vibe Desktop: its
subscriptions, and the delivery of their events as context that starts a turn
in the idle session.

The turn starts first and the ledger is written next, so an event is never
lost: one that finds the session busy, or that a crash cut before the ledger,
is delivered again at the session's next idle moment.

The session's own file stores whether auto-fix is on, the ledger, and a pause:
the checkout left the PR branch, or the wake-ups since the user last wrote are
spent (counted from the session's history). Only the session writes it. Which
session owns a PR lives in the subscription index; any other session shows as
superseded.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
import secrets
from typing import TYPE_CHECKING

from giturlparse import parse as parse_git_url

from vibe.app_server._pull_request_cache import (
    CachedPullRequest,
    PullRequestDetails,
    pull_request_cache,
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
from vibe.app_server._untyped_prompts import (
    NOT_TYPED_BY_USER,
    SUBSCRIPTION_EVENT_DISPLAY_BLOCK,
)
from vibe.app_server._utils import now_ms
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
from vibe.core.git.forge_sync import PullRequestSnapshot
from vibe.core.git.repo import GitRepo
from vibe.core.session.artifacts import GitHubPullRequestDetails
from vibe.core.subscriptions import (
    MAX_CONSECUTIVE_WAKEUPS,
    GitHubPullRequestSource,
    Subscription,
    SubscriptionEvent,
    evaluate_guards,
    github_pull_request_routing_key,
)
from vibe.observability.logging import logger
from vibe.user_content import UserDisplayContent

if TYPE_CHECKING:
    from vibe.app_server._config_changes import ConfigChanges
    from vibe.app_server._runtime_session_port import RuntimeSessionPort
    from vibe.app_server._session_artifacts import SessionArtifactService
    from vibe.app_server._session_backend_services import SessionBackendServices
    from vibe.core.config import VibeConfigSchema
    from vibe.core.trusted_folders import TrustedFoldersManager
    from vibe.core.types import SessionMetadata

__all__ = [
    "SUBSCRIPTION_EVENT_DISPLAY_BLOCK",
    "SubscriptionsAdapter",
    "apply_enabled",
    "archived_session_error",
    "auto_fixable_keys",
    "logged",
    "project_subscription",
    "publish_subscribed_keys",
    "pull_request_routing_keys",
    "wake_turns_since_user",
]

_SOURCE = GitHubPullRequestSource()
# The history read to find the user's last message, doubled until it is found.
_BUDGET_FIRST_WINDOW = 200
# Past this, a session with no message of the user's in reach counts as spent.
_BUDGET_SCAN_CAP = 3200
# What one wake turn reads at most; the events past it wait for the next turn.
_MAX_TURN_EVENTS = 20
_MAX_TURN_CHARS = 40_000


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
        )
    return PublicSubscription(
        external_key=subscription.external_key,
        enabled=subscription.enabled,
        state=subscription.state,
        pause_reason=subscription.pause_reason,
    )


def wake_turns_since_user(entries: Sequence[Mapping[str, object]]) -> tuple[int, bool]:
    """How many turns auto-fix started after the user last wrote to the
    session, and whether that message is among ``entries``.

    A prompt a scheduled loop fired, or a message another session sent, is not
    the user writing.
    """
    woken: set[str] = set()
    for entry in reversed(entries):
        is_user_message = entry.get("type") == "message" and entry.get("role") == "user"
        if not is_user_message:
            continue
        if entry.get("source") in {"turn_start", "turn_steer"}:
            if not _display_markers(entry) & NOT_TYPED_BY_USER:
                return len(woken), True
            continue
        turn_id = entry.get("turnId")
        if isinstance(turn_id, str) and SUBSCRIPTION_EVENT_DISPLAY_BLOCK in (
            _display_markers(entry)
        ):
            woken.add(turn_id)
    return len(woken), False


@dataclass(frozen=True, slots=True)
class _BudgetScan:
    newest_id: object
    turns: int


def _newest_id(entries: Sequence[Mapping[str, object]]) -> object:
    return entries[-1].get("id") if entries else None


def _continued_scan(
    entries: Sequence[Mapping[str, object]], previous: _BudgetScan | None
) -> _BudgetScan | None:
    """The count since the user last wrote, from the entries newer than where
    ``previous`` ended; ``None`` when that point is not among ``entries`` (a
    first scan, or a rewind dropped it).
    """
    if previous is None or previous.newest_id is None:
        return None
    ids = [entry.get("id") for entry in entries]
    if previous.newest_id not in ids:
        return None
    newer = entries[ids.index(previous.newest_id) + 1 :]
    turns, found_user = wake_turns_since_user(newer)
    return _BudgetScan(
        _newest_id(entries), turns if found_user else previous.turns + turns
    )


def _display_markers(entry: Mapping[str, object]) -> set[object]:
    display = entry.get("userDisplayContent")
    if not isinstance(display, Mapping):
        return set()
    content = display.get("content")
    if not isinstance(content, list):
        return set()
    return {part.get("type") for part in content if isinstance(part, Mapping)}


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
                and _pushes_to(repo, snapshot.source_branch, snapshot.source_repository)
            )
    except GitError:
        return False


def _pushes_to(repo: GitRepo, branch: str, repository: str) -> bool:
    url = repo.push_remote_url(branch)
    if url is None:
        return False
    # The path names the repository: an SSH host alias (`git@github-work:o/r`)
    # or `ssh.github.com:443` is GitHub under another host name. giturlparse
    # files every unknown host, aliases included, under GitLab, so only a host
    # that names another forge, or a subgroup GitHub never has, rules it out.
    parsed = parse_git_url(url)
    if not parsed.valid or not parsed.owner or not parsed.repo or parsed.groups:
        return False
    host = parsed.host.lower()
    if "gitlab" in host or "bitbucket" in host:
        return False
    return f"{parsed.owner}/{parsed.repo}".lower() == repository.lower()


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
                and _pushes_to(repo, snapshot.source_branch, snapshot.source_repository)
            }
    except GitError:
        return set()


class SubscriptionsAdapter:
    """The subscriptions half of the Unified backend adapter."""

    _closed: bool
    _subscriptions: SessionSubscriptions
    _subscriptions_lock: asyncio.Lock
    _subscription_tasks: set[asyncio.Task[None]]
    # While the session follows config changes: whether it offered auto-fix
    # last, and how to stop following.
    _subscriptions_offered: bool
    _stop_following_config: Callable[[], None] | None
    # The session this one replaces on screen, until this one is saved: the
    # source keeps its claims till then, and this session delivers for it.
    _carried_from: str | None
    # Where the last budget scan ended, so the next reads only what came since.
    _budget_scan: _BudgetScan | None
    # Whether an open session carries this one, set by the host that holds both.
    _carried_elsewhere: Callable[[], bool]
    _last_subscriptions_update: tuple[bool, list[PublicSubscription], list[str]] | None
    _pending_startup_notices: list[tuple[str, str]]
    _storage_root: str

    if TYPE_CHECKING:
        _session: RuntimeSessionPort
        _metadata: SessionMetadata | None
        _artifact_service: SessionArtifactService
        _services: SessionBackendServices | None
        _worktree_trust_store: TrustedFoldersManager

        @property
        def session_id(self) -> str: ...

        @property
        def cwd(self) -> str | None: ...

        async def _prepare_subscription_turn(self) -> None: ...

        async def _start_subscription_turn(
            self, params: TurnStartParams
        ) -> Callable[[], Awaitable[None]] | None: ...

        def _session_dir(self) -> Path: ...

        def _persists_to_disk(self) -> bool: ...

        def _subscriptions_config(self) -> VibeConfigSchema: ...

        def _runs_in_desktop(self) -> bool: ...

        def _runs_on_local_runtime(self) -> bool: ...

        def _config_changes(self) -> ConfigChanges: ...

        async def _recent_user_messages(
            self, window: int
        ) -> tuple[list[Mapping[str, object]], bool]: ...

    @property
    def has_subscription_work(self) -> bool:
        return bool(self._subscription_tasks)

    def subscriptions_available(self) -> bool:
        config = self._subscriptions_config()
        return (
            config.enable_pr_monitoring
            and config.experimental_enable_pr_auto_fix
            and self._runs_in_desktop()
            # The target runtime refuses turns with Vibe display content.
            and self._runs_on_local_runtime()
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
        # each PR shows auto-fix paused until the user turns it on again.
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
            spent = await self._apply_budget()
        await self._publish_to_index()
        if not spent:
            self.evaluate_cached_subscriptions()

    def evaluate_cached_subscriptions(self) -> None:
        """Evaluate each subscribed PR from its last read: an event read while
        the session was not loaded is delivered now.
        """
        if not self.subscriptions_available():
            return
        cache = pull_request_cache()
        for subscription in self._subscriptions.snapshot():
            if not subscription.is_evaluated:
                continue
            entry = cache.get(subscription.external_key)
            if entry is not None:
                self.subscription_read(entry)

    def subscription_read(self, entry: CachedPullRequest) -> None:
        subscription = self._subscriptions.find(entry.external_key)
        if subscription is None or not subscription.is_evaluated or self._closed:
            return
        self._spawn_subscription_task(
            self._evaluate_subscription(entry.external_key, entry.snapshot)
        )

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
        # meanwhile wait for the next evaluation.
        if completed:
            self.evaluate_cached_subscriptions()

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
        self, params: SubscriptionsSetParams
    ) -> SubscriptionsSetResponse:
        if not self.subscriptions_available():
            raise SessionBackendError(
                ProtocolErrorCode.INVALID_REQUEST,
                "PR auto-fix is not available for this session.",
            )
        if params.enabled and self._archived():
            raise archived_session_error()
        routing_key = dict(self._pull_request_keys()).get(params.external_key)
        if routing_key is None or (
            params.enabled and params.external_key not in await self._auto_fixable()
        ):
            raise SessionBackendError(
                ProtocolErrorCode.INVALID_PARAMS,
                f"Auto-fix is not available for {params.external_key} in this session.",
            )
        # An unsaved replacement's source holds its claims until the first
        # save moves them, so the switch claims and releases as the source.
        carried_from = None if self._indexed() else self._carried_from
        try:
            async with self._subscriptions_lock:
                subscription = await apply_enabled(
                    self._subscriptions,
                    session_id=carried_from or self.session_id,
                    external_key=params.external_key,
                    routing_key=routing_key,
                    enabled=params.enabled,
                    indexed=self._indexed() or carried_from is not None,
                )
        except (SubscriptionStoreError, SubscriptionIndexError) as exc:
            raise SessionBackendError(
                ProtocolErrorCode.INTERNAL_ERROR, str(exc)
            ) from exc
        await self._emit_subscriptions_updated()
        if params.enabled:
            self.evaluate_cached_subscriptions()
        return SubscriptionsSetResponse(subscription=project_subscription(subscription))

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
            for subscription in self._subscriptions.snapshot():
                if subscription.enabled:
                    await index.claim_unowned(
                        self.session_id, subscription.external_key
                    )
            await self._publish_to_index()
        except SubscriptionIndexError:
            # The turn already runs: it must not fail on who owns the PRs.
            logger.warning(
                "Could not claim PR auto-fix on first save, session_id=%s",
                self.session_id,
                exc_info=True,
            )

    # --- Delivery ------------------------------------------------------------

    async def _evaluate_subscription(
        self, external_key: str, snapshot: PullRequestSnapshot
    ) -> None:
        async with self._subscriptions_lock:
            try:
                changed = await self._deliver_events(external_key, snapshot)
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

    async def _deliver_events(
        self, external_key: str, snapshot: PullRequestSnapshot
    ) -> bool:
        """Deliver the subscription's new events; returns whether the
        subscription may show differently.
        """
        subscription = self._deliverable(external_key)
        if subscription is None:
            return False
        lifted = False
        # Checked before the events: the pause lifts once the checkout is back,
        # whether or not a new event came since.
        if subscription.pause_reason == "checkout_mismatch":
            if not await self._checkout_matches(snapshot):
                return False
            subscription = (
                await self._subscriptions.resume(subscription.id) or subscription
            )
            await self._publish_to_index()
            lifted = True

        def live(key: str) -> bool:
            return _SOURCE.is_live(key, snapshot)

        subscription, trusted = await self._new_trusted_events(
            subscription, snapshot, live
        )
        if not trusted:
            return lifted
        # The events wait, unrecorded, for the user's next message.
        if await self._apply_budget():
            return True
        if not lifted and not await self._checkout_matches(snapshot):
            await self._subscriptions.pause(subscription.id, "checkout_mismatch")
            await self._publish_to_index()
            return True
        await self._deliver_owned(subscription, _turn_batch(trusted), live, snapshot)
        return True

    async def _checkout_matches(self, snapshot: PullRequestSnapshot) -> bool:
        return await asyncio.to_thread(
            _checkout_matches, self.cwd, snapshot, self._worktree_trust_store
        )

    async def _deliver_owned(
        self,
        subscription: Subscription,
        events: Sequence[SubscriptionEvent],
        live: Callable[[str], bool],
        snapshot: PullRequestSnapshot,
    ) -> None:
        await self._prepare_subscription_turn()
        # Read, not locked: holding the machine-wide index while the turn
        # starts would stall every other process's index writes. A claim
        # moved meanwhile costs one more delivery here at most.
        if not self._owns(await subscription_index().owner(subscription.external_key)):
            return
        # Read again: the wait above can outlast a checkout of another branch.
        if not await self._checkout_matches(snapshot):
            await self._subscriptions.pause(subscription.id, "checkout_mismatch")
            await self._publish_to_index()
            return
        finish = await self._start_subscription_turn(
            _event_turn(self.session_id, subscription, events)
        )
        if finish is None:
            return
        try:
            await finish()
        except asyncio.CancelledError:
            # Abandoned: the events start a turn again later.
            raise
        except Exception:
            # The turn runs even when its session failed to save.
            await asyncio.shield(self._record_delivered(subscription, events, live))
            raise
        await asyncio.shield(self._record_delivered(subscription, events, live))

    async def _record_delivered(
        self,
        subscription: Subscription,
        events: Sequence[SubscriptionEvent],
        live: Callable[[str], bool],
    ) -> None:
        for event in events:
            await self._subscriptions.record(
                subscription.id, event.dedupe_key, "delivered", live=live
            )

    def _deliverable(self, external_key: str) -> Subscription | None:
        if self._closed or self._archived() or not self.subscriptions_available():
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
        for event in _SOURCE.events(subscription, snapshot):
            if event.dedupe_key in subscription.ledger:
                continue
            verdict = evaluate_guards(_SOURCE.guards(event.kind), subscription, event)
            if verdict != "skip_untrusted":
                trusted.append(event)
                continue
            subscription = (
                await self._subscriptions.record(
                    subscription.id, event.dedupe_key, "skipped_untrusted", live=live
                )
                or subscription
            )
        return subscription, trusted

    async def _apply_budget(self) -> bool:
        """Pause the subscriptions while the wake-ups since the user last wrote
        are spent, and resume them once the user wrote again; returns whether
        they are spent. Callers hold ``_subscriptions_lock``.
        """
        counted = [
            item
            for item in self._subscriptions.snapshot()
            if item.enabled
            and (item.state == "active" or item.pause_reason == "budget_exhausted")
        ]
        if not counted:
            return False
        spent = await self._budget_spent()
        changed = False
        for item in counted:
            if spent and item.state == "active":
                await self._subscriptions.pause(item.id, "budget_exhausted")
                changed = True
            elif not spent and item.pause_reason == "budget_exhausted":
                await self._subscriptions.resume(item.id)
                changed = True
        if changed:
            await self._publish_to_index()
        return spent

    async def _budget_spent(self) -> bool:
        window = _BUDGET_FIRST_WINDOW
        while True:
            entries, has_older = await self._recent_user_messages(window)
            scan = _continued_scan(entries, self._budget_scan)
            if scan is None:
                turns, found_user = wake_turns_since_user(entries)
                if not found_user and has_older:
                    if window < _BUDGET_SCAN_CAP:
                        window *= 2
                        continue
                    # No message of the user's in reach: fail closed.
                    turns = MAX_CONSECUTIVE_WAKEUPS
                scan = _BudgetScan(_newest_id(entries), turns)
            self._budget_scan = scan
            return scan.turns >= MAX_CONSECUTIVE_WAKEUPS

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

    async def _emit_subscriptions_updated(self) -> None:
        if self._services is None:
            return
        available = self.subscriptions_available()
        subscriptions = await self._projected_subscriptions()
        auto_fixable = await self._auto_fixable()
        # Derived pauses are recomputed on every check: tell clients only what
        # changed.
        update = (available, subscriptions, auto_fixable)
        if update == self._last_subscriptions_update:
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


async def apply_enabled(
    store: SessionSubscriptions,
    *,
    session_id: str,
    external_key: str,
    routing_key: str,
    enabled: bool,
    indexed: bool,
) -> Subscription:
    existing = store.find(external_key) or await store.upsert(
        _new_subscription(external_key, routing_key).model_copy(
            update={"enabled": False}
        )
    )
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
        updated = await store.set_enabled(existing.id, enabled)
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


def _new_subscription(external_key: str, routing_key: str) -> Subscription:
    return Subscription(
        id=f"sub-{secrets.token_hex(8)}",
        source="github_pull_request",
        routing_key=routing_key,
        external_key=external_key,
    )


def _turn_batch(events: Sequence[SubscriptionEvent]) -> list[SubscriptionEvent]:
    batch: list[SubscriptionEvent] = []
    size = 0
    for event in events:
        length = len(_SOURCE.message(event))
        if batch and (
            len(batch) >= _MAX_TURN_EVENTS or size + length > _MAX_TURN_CHARS
        ):
            break
        batch.append(event)
        size += length
    return batch


def _event_turn(
    session_id: str, subscription: Subscription, events: Sequence[SubscriptionEvent]
) -> TurnStartParams:
    return _ContextTurnStartParams(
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


class _ContextTurnStartParams(TurnStartParams):
    as_context: bool = True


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
