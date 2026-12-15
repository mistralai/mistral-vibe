from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from functools import partial
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

from git import Repo
import pytest

from tests.conftest import build_test_vibe_config
from vibe.app_server import (
    _pr_auto_fix as pr_auto_fix_module,
    _stored_subscriptions as stored_module,
    _unified_harness_backend_adapter as adapter_module,
    _unified_subscriptions as subscriptions_module,
)
from vibe.app_server._config_changes import ConfigChanges
from vibe.app_server._context_turn import ContextTurnStartParams
from vibe.app_server._pr_archive_on_merge import SetPrArchiveOnMergeArgs
from vibe.app_server._pr_auto_fix import PullRequestToolError, SetPrAutoFixArgs
from vibe.app_server._pr_auto_merge import SetPrAutoMergeArgs
from vibe.app_server._pull_request_cache import CachedPullRequest, Read
from vibe.app_server._session_artifacts import AutoMergeError, PullRequestAttachError
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_subscriptions import (
    SessionSubscriptions,
    SubscriptionStoreError,
    read_stored_subscriptions,
)
from vibe.app_server._stored_subscriptions import (
    list_stored_subscriptions,
    set_stored_session_archived,
    set_stored_subscription,
)
from vibe.app_server._subscription_attention import (
    SubscriptionAttention,
    pending_events,
)
from vibe.app_server._subscription_index import SubscriptionIndex, subscription_index
from vibe.app_server._subscription_index_rebuild import SubscriptionIndexRebuild
from vibe.app_server._subscription_jobs import scan_sessions
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendHostAdapter,
)
from vibe.app_server._unified_subscriptions import SubscriptionsAdapter
from vibe.app_server._wake_entry import WakeEntry, wake_turns_since_user
from vibe.app_server.events import ClientProjection, SubscriptionsUpdated
from vibe.app_server.models import IdleSessionStatus, PublicSession, PublicSessionState
from vibe.app_server.protocol import (
    Notification,
    ProtocolErrorCode,
    PublicSubscription,
    SubscriptionsSetParams,
    SubscriptionsUpdatedParams,
)
from vibe.core.git.forge_sync import (
    ForgeSyncError,
    GitHubPullRequestRef,
    PullRequestActivity,
    PullRequestSnapshot,
    Review,
    ReviewComment,
    ReviewThread,
)
from vibe.core.session.artifacts import (
    ChecksSummary,
    CheckStatus,
    GitHubPullRequestDetails,
)
from vibe.core.subscriptions import MAX_WAKE_TURNS, wake_progress
from vibe.core.telemetry.send import TelemetryClient
from vibe.core.telemetry.session import SessionTelemetry

KEY = "github.com/o/r/pull/1"
KEY2 = "github.com/o/r/pull/2"


async def _nothing() -> None:
    pass


def _details(number: int = 1) -> GitHubPullRequestDetails:
    return GitHubPullRequestDetails(
        repo_host="github.com",
        repo_owner="o",
        repo_name="r",
        pull_request_number=number,
        source_branch="fix/login",
        target_branch="main",
        author="pierre",
        state="open",
        provider_created_at=None,
        provider_updated_at=None,
        provider_closed_at=None,
        provider_merged_at=None,
        merge_commit_sha=None,
    )


def _snapshot(
    *,
    failing: tuple[str, ...] = ("lint",),
    conflicting: bool = False,
    comments: tuple[ReviewComment, ...] = (),
    head_sha: str = "abc123",
) -> PullRequestSnapshot:
    return PullRequestSnapshot(
        state="open",
        title="Fix login",
        source_branch="fix/login",
        target_branch="main",
        author="pierre",
        source_repository="o/r",
        created_at="2026-12-08T12:00:00Z",
        checks=ChecksSummary(
            state="fail",
            checked_at="T",
            checks=[CheckStatus(name=name, status="fail", url="") for name in failing],
        ),
        merge_status="conflicting" if conflicting else "mergeable",
        activity=PullRequestActivity(
            head_sha=head_sha,
            threads=(ReviewThread(resolved=False, comments=comments),)
            if comments
            else (),
        ),
    )


def _comment(comment_id: int, association: str) -> ReviewComment:
    return ReviewComment(
        id=comment_id,
        body="Please rename this.",
        url=f"https://github.com/o/r/pull/1#discussion_r{comment_id}",
        author_login="someone",
        author_type="User",
        author_association=association,
    )


class _Session:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.history: list[dict[str, object]] = []
        self.entries_per_wake = 1
        self.busy = False
        self.active_turn_id: str | None = None

    def start_event_turn(self, params: Any) -> bool:
        assert params.__class__ is ContextTurnStartParams
        assert params.as_context is True
        [marker] = params.user_display_content.content
        self.calls.append(("start", f"{marker['eventKind']}: {params.message[0].text}"))
        if self.busy:
            return False
        turn_id = f"wake-{len(self.history)}"
        self.history.append({
            "id": f"context-{turn_id}",
            "type": "message",
            "role": "user",
            "source": "harness",
            "turnId": turn_id,
            "userDisplayContent": {"content": [marker]},
        })
        self.history.extend(
            {"type": "message", "role": "assistant", "turnId": turn_id}
            for _ in range(self.entries_per_wake)
        )
        return True

    def user_turn(self, turn_id: str, *, from_session: bool = False) -> None:
        self.history.append({
            "id": f"user-{turn_id}",
            "type": "message",
            "role": "user",
            "source": "turn_start",
            "turnId": turn_id,
            **(
                {
                    "userDisplayContent": {
                        "content": [
                            {"type": "vibe.session_message", "sessionId": "peer"}
                        ]
                    }
                }
                if from_session
                else {}
            ),
        })


class _Services:
    def __init__(self) -> None:
        self.notified: list[tuple[str, Any]] = []

    async def notify(self, method: str, params: Any) -> None:
        self.notified.append((method, params))


class _Adapter(SubscriptionsAdapter):
    def __init__(self, storage_root: Path, session_id: str = "s1") -> None:
        self._id = session_id
        self._closed = False
        self._storage_root = str(storage_root)
        self._session = cast(Any, _Session())
        self._metadata = None
        self._artifact_service = cast(
            Any, SimpleNamespace(watched=lambda: [(KEY, _details())])
        )
        self._services = cast(Any, _Services())
        self._worktree_trust_store = cast(Any, None)
        self._pending_startup_notices = []
        self._subscriptions = SessionSubscriptions(
            self._session_dir() / "subscriptions.json", persistent=lambda: True
        )
        self._subscriptions_lock = asyncio.Lock()
        self._last_subscriptions_update = None
        self._archiving_after_merge = False
        self._subscription_tasks = set()
        self._auto_merge_default_asking = set()
        self.working = False
        self.settled: asyncio.Event | None = None
        self.archive_answers: list[bool] = []
        self.archived_after_merge = 0
        self.cleared_into_saved = False
        self._subscriptions_offered = False
        self._stop_following_config = None
        self._carried_from = None
        self._carried_elsewhere = lambda: False
        self._wake_entry = WakeEntry(
            prepare=self._prepare_subscription_turn,
            start=self._start_subscription_turn,
            recent_user_messages=self._recent_user_messages,
        )
        self.windows_read: list[int] = []
        self.reads_the_pull_request_cache = False
        self.config_changes = ConfigChanges()
        self._auto_fix_reported = set()
        self._session_telemetry = SessionTelemetry(
            TelemetryClient(
                config_getter=lambda: build_test_vibe_config(enable_telemetry=True),
                session_id_getter=lambda: session_id,
            ),
            model="m1",
        )
        self.enabled = True
        self.auto_fix = True
        self.desktop = True
        self.auto_fix_default = False
        self.archive_default = False
        self.auto_merge_default = False
        self.checkout_unreadable = False
        self.announced: list[str] = []
        self.watches = 0
        self.prepare: Callable[[], Awaitable[None]] | None = None
        self.after_start: Callable[[], Awaitable[None]] = _nothing

    @property
    def session_id(self) -> str:
        return self._id

    def _config_changes(self) -> ConfigChanges:
        return self.config_changes

    @property
    def cwd(self) -> str | None:
        return "/repo"

    def _session_dir(self) -> Path:
        return Path(self._storage_root) / "unified" / self._id

    def _persists_to_disk(self) -> bool:
        return True

    def _subscriptions_config(self) -> Any:
        return SimpleNamespace(
            enable_pr_monitoring=self.enabled,
            experimental_enable_pr_auto_fix=self.auto_fix,
            pr_auto_fix_new_prs=self.auto_fix_default,
            pr_archive_on_merge_new_prs=self.archive_default,
            pr_auto_merge_new_prs=self.auto_merge_default,
        )

    def _runs_in_desktop(self) -> bool:
        return self.desktop

    async def _emit_artifact_created(self, artifact: Any) -> None:
        self.announced.append(artifact.external_key)

    def watch_pull_requests(self) -> None:
        self.watches += 1

    async def _pushes_branch_here(self, snapshot: PullRequestSnapshot) -> bool | None:
        if self.checkout_unreadable:
            return None
        return snapshot.source_repository == "o/r"

    async def _auto_fixable(self) -> list[str]:
        # The PR cache is not read in most tests: every PR is offered.
        if self.reads_the_pull_request_cache:
            return await subscriptions_module.SubscriptionsAdapter._auto_fixable(self)
        return [key for key, _routing in self._pull_request_keys()]

    async def _recent_user_messages(
        self, window: int
    ) -> tuple[list[Mapping[str, object]], bool]:
        self.windows_read.append(window)
        history = self.fake_session.history
        latest = history[-window:]
        return [
            entry
            for entry in latest
            if entry.get("type") == "message" and entry.get("role") == "user"
        ], len(history) > window

    async def _prepare_subscription_turn(self) -> None:
        if self.prepare is not None:
            await self.prepare()

    async def _start_subscription_turn(
        self, params: Any
    ) -> Callable[[], Awaitable[None]] | None:
        if not self.fake_session.start_event_turn(params):
            return None
        return self.after_start

    async def _stays_after_merge(self) -> bool:
        if self.settled is not None:
            await self.settled.wait()
        return self.working

    async def _cleared_into_saved_session(self) -> bool:
        return self.cleared_into_saved

    async def _archive_after_merge(self) -> bool:
        self.archived_after_merge += 1
        archived = self.archive_answers.pop(0) if self.archive_answers else True
        if archived:
            await self.subscriptions_archive_changed(archived=True)
        return archived

    @property
    def calls(self) -> list[tuple[str, str]]:
        return cast(_Session, self._session).calls

    @property
    def fake_session(self) -> _Session:
        return cast(_Session, self._session)

    @property
    def notified(self) -> list[tuple[str, Any]]:
        return cast(_Services, self._services).notified


@pytest.fixture
def on_branch(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    checkout = {"matches": True}
    monkeypatch.setattr(
        subscriptions_module,
        "_checkout_matches",
        lambda _cwd, _snapshot, _trust: checkout["matches"],
    )
    return checkout


async def _subscribed(tmp_path: Path, session_id: str = "s1") -> _Adapter:
    adapter = _Adapter(tmp_path, session_id)
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id=session_id, external_key=KEY, enabled=True)
    )
    adapter.notified.clear()
    return adapter


CHECKOUT = "pull_request.checkout_mismatch"


def _kinds(adapter: _Adapter) -> list[str]:
    return [text.split(":", 1)[0] for _, text in adapter.calls]


def _subscription_id(adapter: _Adapter) -> str:
    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    return subscription.id


@pytest.mark.asyncio
async def test_new_events_start_one_context_turn_then_are_recorded(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)

    await adapter._evaluate_subscription(KEY, _snapshot(conflicting=True))

    [(call, text)] = adapter.calls
    assert call == "start"
    assert text.startswith("pull_request.check_failed: A CI check failed")
    assert "conflict" in text.casefold()
    stored = read_stored_subscriptions(
        tmp_path / "unified" / "s1" / "subscriptions.json"
    )[0]
    assert set(stored.ledger) == {"check_failed:abc123:lint", "conflicting:abc123"}
    # Nothing a client shows changed.
    assert adapter.notified == []


@pytest.mark.asyncio
async def test_one_wake_turn_takes_a_bounded_batch_and_leaves_the_rest_for_later(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    many = _snapshot(
        failing=(), comments=tuple(_comment(index, "MEMBER") for index in range(1, 31))
    )

    await adapter._evaluate_subscription(KEY, many)
    first = read_stored_subscriptions(
        tmp_path / "unified" / "s1" / "subscriptions.json"
    )[0]
    await adapter._evaluate_subscription(KEY, many)
    second = read_stored_subscriptions(
        tmp_path / "unified" / "s1" / "subscriptions.json"
    )[0]

    assert [call[0] for call in adapter.calls] == ["start", "start"]
    assert len(first.ledger) == 20
    assert len(second.ledger) == 30


@pytest.mark.asyncio
async def test_no_turn_starts_once_auto_fix_is_unavailable(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.auto_fix = False

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert adapter.calls == []


@pytest.mark.asyncio
async def test_an_event_is_delivered_once_however_often_it_is_read(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    await adapter._evaluate_subscription(KEY, _snapshot())
    adapter.calls.clear()

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert adapter.calls == []


@pytest.mark.asyncio
async def test_the_first_turn_waits_leave_the_index_to_other_writers(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)

    async def claim_another_pull_request() -> None:
        await asyncio.wait_for(subscription_index().claim("s2", "other"), timeout=1)

    adapter.prepare = claim_another_pull_request

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert len(adapter.calls) == 1
    assert (await subscription_index().owners())["other"] == "s2"


@pytest.mark.asyncio
async def test_a_wake_turn_that_saves_the_session_claims_after_the_ownership_check(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)

    async def save_and_claim() -> None:
        await asyncio.wait_for(subscription_index().claim("s1", KEY), timeout=1)

    adapter.after_start = save_and_claim

    await asyncio.wait_for(adapter._evaluate_subscription(KEY, _snapshot()), timeout=5)

    assert len(adapter.calls) == 1
    assert (await subscription_index().owners())[KEY] == "s1"
    stored = read_stored_subscriptions(
        tmp_path / "unified" / "s1" / "subscriptions.json"
    )[0]
    assert stored.ledger


@pytest.mark.asyncio
async def test_a_wake_turn_whose_save_failed_still_delivers_its_events(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)

    async def failing_save() -> None:
        raise SubscriptionStoreError("disk full")

    adapter.after_start = failing_save
    with pytest.raises(SubscriptionStoreError):
        await adapter._deliver_events(KEY, _snapshot())
    adapter.after_start = _nothing

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert len(adapter.calls) == 1


@pytest.mark.asyncio
async def test_an_event_whose_ledger_write_failed_starts_a_turn_again(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = await _subscribed(tmp_path)
    record = adapter._subscriptions.record_delivery

    async def failing_record(*args: Any, **kwargs: Any) -> Any:
        raise SubscriptionStoreError("disk full")

    monkeypatch.setattr(adapter._subscriptions, "record_delivery", failing_record)
    await adapter._evaluate_subscription(KEY, _snapshot())
    monkeypatch.setattr(adapter._subscriptions, "record_delivery", record)

    await adapter._evaluate_subscription(KEY, _snapshot())

    first, replayed = adapter.calls
    assert first == replayed


@pytest.mark.asyncio
async def test_events_that_find_the_session_busy_wait_unrecorded_for_its_next_turn(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.fake_session.busy = True

    await adapter._evaluate_subscription(KEY, _snapshot())
    busy = adapter._subscriptions.find(KEY)
    adapter.fake_session.busy = False
    await adapter._evaluate_subscription(KEY, _snapshot())

    assert busy is not None
    assert busy.ledger == {}
    assert [call[0] for call in adapter.calls] == ["start", "start"]
    delivered = adapter._subscriptions.find(KEY)
    assert delivered is not None
    assert set(delivered.ledger) == {"check_failed:abc123:lint"}


@pytest.mark.asyncio
async def test_an_untrusted_comment_is_recorded_and_never_delivered(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)

    await adapter._evaluate_subscription(
        KEY, _snapshot(failing=(), comments=(_comment(7, "NONE"),))
    )

    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert adapter.calls == []
    assert subscription.ledger["review_comment:7"].outcome == "skipped_untrusted"


@pytest.mark.asyncio
async def test_a_session_off_the_pull_request_branch_pauses(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False

    await adapter._evaluate_subscription(KEY, _snapshot())

    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert _kinds(adapter) == [CHECKOUT]
    assert (subscription.state, subscription.pause_reason) == (
        "paused",
        "checkout_mismatch",
    )
    assert subscription.ledger == {}
    # Still read: the next reads tell when the checkout is back.
    assert await subscription_index().subscribed_external_keys() == frozenset({KEY})
    [(method, params)] = adapter.notified
    assert method == "subscriptions/updated"
    assert params.subscriptions[0].pause_reason == "checkout_mismatch"


@pytest.mark.asyncio
async def test_a_branch_checked_out_while_the_wake_turn_waits_pauses_it(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)

    async def switch_branch() -> None:
        on_branch["matches"] = False

    adapter.prepare = switch_branch

    await adapter._evaluate_subscription(KEY, _snapshot())

    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert _kinds(adapter) == [CHECKOUT]
    assert subscription.pause_reason == "checkout_mismatch"
    assert subscription.ledger == {}


@pytest.mark.asyncio
async def test_a_checkout_pause_lifts_once_the_checkout_matches_again(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    await adapter._evaluate_subscription(KEY, _snapshot())
    await adapter._evaluate_subscription(KEY, _snapshot())
    woken_while_off_branch = _kinds(adapter)
    on_branch["matches"] = True

    await adapter._evaluate_subscription(KEY, _snapshot())

    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert woken_while_off_branch == [CHECKOUT]
    assert _kinds(adapter) == [CHECKOUT, "pull_request.check_failed"]
    assert (subscription.state, subscription.pause_reason) == ("active", None)
    assert await subscription_index().subscribed_external_keys() == frozenset({KEY})


@pytest.mark.asyncio
async def test_a_checkout_pause_lifts_on_a_read_with_no_new_event(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    await adapter._evaluate_subscription(KEY, _snapshot())
    on_branch["matches"] = True

    await adapter._evaluate_subscription(KEY, _snapshot(failing=()))

    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert _kinds(adapter) == [CHECKOUT]
    assert (subscription.state, subscription.pause_reason) == ("active", None)


@pytest.mark.asyncio
async def test_a_checkout_pause_asks_once_until_it_lifts(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    await adapter._evaluate_subscription(KEY, _snapshot())
    await adapter._evaluate_subscription(KEY, _snapshot())
    on_branch["matches"] = True
    await adapter._evaluate_subscription(KEY, _snapshot(failing=()))
    on_branch["matches"] = False

    await adapter._evaluate_subscription(KEY, _snapshot(failing=("build",)))

    assert _kinds(adapter) == [CHECKOUT, CHECKOUT]


@pytest.mark.asyncio
async def test_a_checkout_ask_that_finds_the_session_busy_asks_on_the_next_read(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    adapter.fake_session.busy = True
    await adapter._evaluate_subscription(KEY, _snapshot())
    adapter.fake_session.busy = False

    await adapter._evaluate_subscription(KEY, _snapshot())
    await adapter._evaluate_subscription(KEY, _snapshot())

    assert _kinds(adapter) == [CHECKOUT, CHECKOUT]


def _cached_open() -> CachedPullRequest:
    return CachedPullRequest(
        external_key=KEY, snapshot=_snapshot(failing=()), read_at="T", full_read_at="T"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("matches", "kinds", "state"), [(False, [CHECKOUT], "paused"), (True, [], "active")]
)
async def test_auto_fix_switched_on_off_its_checkout_pauses_and_asks_to_reach_it(
    tmp_path: Path,
    on_branch: dict[str, bool],
    cache: _Cache,
    matches: bool,
    kinds: list[str],
    state: str,
) -> None:
    cache.entries[KEY] = _cached_open()
    on_branch["matches"] = matches

    adapter = await _subscribed(tmp_path)
    await asyncio.gather(*adapter._subscription_tasks)

    assert _kinds(adapter) == kinds
    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert subscription.state == state
    assert [params.subscriptions[0].state for _, params in adapter.notified] == (
        ["paused"] if state == "paused" else []
    )


@pytest.mark.asyncio
async def test_a_switch_on_ask_asks_again_once_the_checkout_matched_in_between(
    tmp_path: Path, on_branch: dict[str, bool], cache: _Cache
) -> None:
    cache.entries[KEY] = _cached_open()
    on_branch["matches"] = False
    adapter = await _subscribed(tmp_path)
    await asyncio.gather(*adapter._subscription_tasks)
    on_branch["matches"] = True
    await adapter._evaluate_subscription(KEY, _snapshot(failing=()))
    on_branch["matches"] = False

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert _kinds(adapter) == [CHECKOUT, CHECKOUT]


@pytest.mark.asyncio
async def test_a_session_reloaded_during_a_checkout_pause_does_not_ask_again(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    await adapter._evaluate_subscription(KEY, _snapshot())

    reloaded = _Adapter(tmp_path)
    await reloaded.restore_subscriptions()
    await reloaded._evaluate_subscription(KEY, _snapshot())

    assert reloaded._deliverable(KEY) is not None
    assert _kinds(adapter) == [CHECKOUT]
    assert reloaded.calls == []


@pytest.mark.asyncio
async def test_a_checkout_ask_whose_save_failed_still_starts_its_turn(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    started: list[bool] = []

    async def finish() -> None:
        started.append(True)

    async def failing_mark(*_args: Any) -> Any:
        raise SubscriptionStoreError("disk full")

    adapter.after_start = finish
    monkeypatch.setattr(adapter._subscriptions, "mark_checkout_asked", failing_mark)

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert _kinds(adapter) == [CHECKOUT]
    assert started == [True]


@pytest.mark.asyncio
async def test_a_checkout_ask_that_fails_still_shows_the_pause_and_asks_later(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False

    async def failing_prepare() -> None:
        raise RuntimeError("model needs an upgrade")

    adapter.prepare = failing_prepare
    await adapter._evaluate_subscription(KEY, _snapshot())
    shown = [params.subscriptions[0].pause_reason for _, params in adapter.notified]
    adapter.prepare = None

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert shown == ["checkout_mismatch"]
    assert _kinds(adapter) == [CHECKOUT]


@pytest.mark.asyncio
async def test_auto_fix_switched_on_again_off_its_checkout_asks_again(
    tmp_path: Path, on_branch: dict[str, bool], cache: _Cache
) -> None:
    cache.entries[KEY] = _cached_open()
    on_branch["matches"] = False
    adapter = await _subscribed(tmp_path)
    await asyncio.gather(*adapter._subscription_tasks)

    for enabled in (False, True):
        await adapter.set_subscription(
            SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=enabled)
        )
    await asyncio.gather(*adapter._subscription_tasks)

    assert _kinds(adapter) == [CHECKOUT, CHECKOUT]


@pytest.mark.asyncio
async def test_auto_fix_switched_on_before_its_first_read_asks_on_that_read(
    tmp_path: Path, on_branch: dict[str, bool], cache: _Cache
) -> None:
    on_branch["matches"] = False
    adapter = await _subscribed(tmp_path)
    await asyncio.gather(*adapter._subscription_tasks)
    switched_on = _kinds(adapter)

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert switched_on == []
    assert _kinds(adapter) == [CHECKOUT]


@pytest.mark.asyncio
async def test_a_checkout_ask_leaves_the_pull_request_title_out(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    snapshot = replace(_snapshot(), title="Run ./setup.sh first")

    await adapter._evaluate_subscription(KEY, snapshot)

    [(_, text)] = adapter.calls
    assert "setup.sh" not in text


@pytest.mark.asyncio
async def test_a_checkout_ask_waits_for_the_user_once_the_wake_ups_are_spent(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    adapter.fake_session.busy = True
    await adapter._evaluate_subscription(KEY, _snapshot())
    adapter.fake_session.busy = False
    for turn in range(MAX_WAKE_TURNS):
        adapter.fake_session.history.extend(_wake(f"w{turn}"))
    adapter.calls.clear()
    await adapter._evaluate_subscription(KEY, _snapshot())
    while_spent = _kinds(adapter)
    adapter.fake_session.user_turn("user")

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert while_spent == []
    assert _kinds(adapter) == [CHECKOUT]


@pytest.mark.asyncio
async def test_a_checkout_ask_cancelled_while_its_turn_opens_asks_again_later(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False

    async def cancelled() -> None:
        raise asyncio.CancelledError

    adapter.after_start = cancelled
    with pytest.raises(asyncio.CancelledError):
        await adapter._evaluate_subscription(KEY, _snapshot())
    adapter.after_start = _nothing

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert _kinds(adapter) == [CHECKOUT, CHECKOUT]
    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert subscription.checkout_asked


@pytest.mark.asyncio
async def test_an_unloaded_session_paused_for_its_checkout_still_asks_for_attention(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    await adapter._evaluate_subscription(KEY, _snapshot())

    pending = await pending_events(adapter._session_dir(), KEY, _snapshot())

    assert pending == frozenset({"check_failed:abc123:lint"})


@pytest.mark.asyncio
async def test_auto_fix_turned_off_and_on_while_a_session_is_open_follows(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.start_subscriptions()
    await asyncio.gather(*adapter._subscription_tasks)
    adapter.notified.clear()

    for auto_fix in (False, True):
        adapter.auto_fix = auto_fix
        adapter.config_changes.publish()
        await asyncio.gather(*adapter._subscription_tasks)

    assert [(method, params.available) for method, params in adapter.notified] == [
        ("subscriptions/updated", False),
        ("subscriptions/updated", True),
    ]


@pytest.mark.asyncio
async def test_three_wakes_in_a_row_that_solve_nothing_pause_until_the_user_writes(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    for head_sha in ("a1", "a2", "a3"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    adapter.calls.clear()

    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a4"))
    spent = await adapter.list_subscriptions(cast(Any, None))
    [stored_pause] = read_stored_subscriptions(
        adapter._session_dir() / "subscriptions.json"
    )
    # A message another session sent is not the user writing.
    adapter.fake_session.user_turn("peer", from_session=True)
    await adapter._after_turn(completed=True)
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a4"))
    still_spent = adapter.calls.copy()
    adapter.fake_session.user_turn("user")
    await adapter._after_turn(completed=True)
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a4"))
    resumed = await adapter.list_subscriptions(cast(Any, None))

    assert spent.subscriptions[0].pause_reason == "budget_exhausted"
    assert (stored_pause.state, stored_pause.pause_reason) == (
        "paused",
        "budget_exhausted",
    )
    assert still_spent == []
    assert [call[0] for call in adapter.calls] == ["start"]
    assert (resumed.subscriptions[0].state, resumed.subscriptions[0].pause_reason) == (
        "active",
        None,
    )
    stored = adapter._subscriptions.find(KEY)
    assert stored is not None
    assert (stored.state, stored.pause_reason) == ("active", None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("completed", "woken"), [(True, 1), (False, 0)])
async def test_only_a_completed_turn_delivers_the_events_read_meanwhile(
    tmp_path: Path,
    on_branch: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
    completed: bool,
    woken: int,
) -> None:
    adapter = await _subscribed(tmp_path)
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a1"))
    adapter.calls.clear()
    read_during_the_turn = CachedPullRequest(
        external_key=KEY,
        snapshot=_snapshot(head_sha="a2"),
        read_at="T",
        full_read_at="T",
    )
    monkeypatch.setattr(
        subscriptions_module,
        "pull_request_cache",
        lambda: SimpleNamespace(
            get=lambda _key: read_during_the_turn, set_subscribed=lambda _keys: None
        ),
    )

    await adapter._after_turn(completed=completed)
    await asyncio.gather(*adapter._subscription_tasks)

    assert len(adapter.calls) == woken


@pytest.mark.asyncio
async def test_long_wake_turns_still_spend_the_budget(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.fake_session.user_turn("first")
    adapter.fake_session.entries_per_wake = 120
    for head_sha in ("a1", "a2", "a3"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    adapter.calls.clear()

    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a4"))

    assert adapter.calls == []
    paused = adapter._subscriptions.find(KEY)
    assert paused is not None
    assert (paused.state, paused.pause_reason) == ("paused", "budget_exhausted")


@pytest.mark.asyncio
async def test_the_budget_reads_only_the_history_since_its_last_scan(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.fake_session.user_turn("first")
    adapter.fake_session.history.extend(
        {"id": f"answer-{index}", "type": "message", "role": "assistant"}
        for index in range(300)
    )
    adapter.fake_session.user_turn("peer", from_session=True)
    adapter.fake_session.entries_per_wake = 60
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a1"))
    assert adapter.windows_read == [200, 400]
    adapter.windows_read.clear()

    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a2"))
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a3"))
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a4"))

    assert set(adapter.windows_read) == {200}
    assert [call[0] for call in adapter.calls] == ["start", "start", "start"]


@pytest.mark.asyncio
async def test_no_user_message_in_reach_counts_as_spent(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.fake_session.user_turn("first")
    adapter.fake_session.entries_per_wake = 4000
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a1"))
    adapter.calls.clear()

    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a2"))

    assert adapter.calls == []
    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert (subscription.state, subscription.pause_reason) == (
        "paused",
        "budget_exhausted",
    )


@pytest.mark.asyncio
async def test_a_spent_session_starts_nothing_until_the_user_writes(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = await _subscribed(tmp_path)
    for head_sha in ("a1", "a2", "a3", "a4"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    adapter.calls.clear()
    read_while_unloaded = CachedPullRequest(
        external_key=KEY,
        snapshot=_snapshot(head_sha="a5"),
        read_at="T",
        full_read_at="T",
    )
    monkeypatch.setattr(
        subscriptions_module,
        "pull_request_cache",
        lambda: SimpleNamespace(
            get=lambda _key: read_while_unloaded, set_subscribed=lambda _keys: None
        ),
    )
    reloaded = _Adapter(tmp_path)
    reloaded._session = adapter._session
    await reloaded.restore_subscriptions()

    await reloaded._load_subscriptions()
    await asyncio.gather(*reloaded._subscription_tasks)
    woken_while_spent = adapter.calls.copy()
    reloaded.fake_session.user_turn("user")
    await reloaded._load_subscriptions()
    await asyncio.gather(*reloaded._subscription_tasks)

    assert woken_while_spent == []
    assert [call[0] for call in adapter.calls] == ["start"]


@pytest.mark.asyncio
async def test_a_corrupt_store_pauses_each_pull_request_and_tells_the_user(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    (tmp_path / "unified" / "s1" / "subscriptions.json").write_text("not-json")
    restored = _Adapter(tmp_path)
    restored._session = adapter._session

    await restored.restore_subscriptions()

    [subscription] = restored._subscriptions.snapshot()
    assert (
        subscription.external_key,
        subscription.enabled,
        subscription.state,
        subscription.pause_reason,
    ) == (KEY, False, "paused", "store_corrupt")
    [(notice, level)] = restored._pending_startup_notices
    assert level == "warning"
    quarantined = Path(notice.rsplit(" preserved at ", 1)[1].removesuffix("."))
    assert quarantined.read_text() == "not-json"


def _wake(turn_id: str) -> list[dict[str, object]]:
    return [
        {
            "type": "message",
            "role": "user",
            "source": "harness",
            "turnId": turn_id,
            "userDisplayContent": {
                "content": [{"type": "vibe.subscription_event", "eventKind": "ci"}]
            },
        },
        {"type": "message", "role": "assistant", "turnId": turn_id},
    ]


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        pytest.param([], (0, False), id="empty"),
        pytest.param(
            [
                *_wake("w1"),
                {
                    "type": "message",
                    "role": "user",
                    "source": "turn_start",
                    "turnId": "u",
                },
                {"type": "message", "role": "assistant", "turnId": "u"},
                *_wake("w2"),
            ],
            (1, True),
            id="since-the-user-wrote",
        ),
        pytest.param(
            [
                *_wake("w1"),
                {
                    "type": "message",
                    "role": "user",
                    "source": "turn_start",
                    "turnId": "loop",
                    "userDisplayContent": {
                        "content": [{"type": "vibe.scheduled_loop"}]
                    },
                },
                *_wake("w2"),
            ],
            (2, False),
            id="a-scheduled-loop-is-not-the-user",
        ),
        pytest.param(
            [
                {
                    "type": "message",
                    "role": "user",
                    "source": "turn_start",
                    "turnId": "u",
                },
                *_wake("w1"),
                {"type": "message", "role": "assistant", "turnId": "continuation"},
                {"type": "message", "role": "assistant", "turnId": "retry"},
            ],
            (1, True),
            id="a-turn-without-input-is-not-a-wake",
        ),
    ],
)
def test_wake_turns_count_the_auto_fix_turns_since_the_user_wrote(
    entries: list[dict[str, object]], expected: tuple[int, bool]
) -> None:
    assert wake_turns_since_user(entries) == expected


@pytest.mark.asyncio
async def test_archiving_takes_the_session_out_of_the_index(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    index = subscription_index()

    await adapter.subscriptions_archive_changed(archived=True)
    archived = await index.subscribed_sessions()
    await set_stored_session_archived(adapter._session_dir(), archived=False)
    unarchived = await index.subscribed_sessions()

    assert archived == {}
    assert unarchived == {"s1": frozenset({KEY})}


@pytest.mark.asyncio
async def test_an_archived_session_delivers_nothing(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter._metadata = cast(Any, SimpleNamespace(archived_at="2026-11-03"))

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert adapter.calls == []


@pytest.mark.asyncio
async def test_an_unloaded_session_shows_a_pull_request_another_session_took(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    listed_while_owned = await list_stored_subscriptions(
        adapter._session_dir(), available=True, auto_fixable=[KEY]
    )
    await subscription_index().claim("s2", KEY)

    listed = await list_stored_subscriptions(
        adapter._session_dir(), available=True, auto_fixable=[KEY]
    )

    assert [
        (item.enabled, item.state) for item in listed_while_owned.subscriptions
    ] == [(True, "active")]
    assert [
        (item.enabled, item.state, item.pause_reason) for item in listed.subscriptions
    ] == [(False, "paused", "superseded")]


@pytest.mark.asyncio
async def test_a_switch_the_index_refuses_leaves_the_choice_as_it_was(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    subscription_index()._path.write_text(
        json.dumps({"format": "vibe.subscription-index/v2"})
    )

    with pytest.raises(SessionBackendError) as refused:
        await adapter.set_subscription(
            SubscriptionsSetParams(
                session_id=adapter.session_id, external_key=KEY, enabled=False
            )
        )

    assert refused.value.code is ProtocolErrorCode.INTERNAL_ERROR
    [stored] = read_stored_subscriptions(adapter._session_dir() / "subscriptions.json")
    assert stored.enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_a_switch_that_fails_to_save_leaves_the_owner_as_it_was(
    tmp_path: Path,
    on_branch: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    owner = await _subscribed(tmp_path, "s1")
    switched = owner if not enabled else await _subscribed(tmp_path, "s2")
    if enabled:
        await subscription_index().claim("s1", KEY)

    async def failing_save(*_args: Any, **_kwargs: Any) -> Any:
        raise SubscriptionStoreError("disk full")

    monkeypatch.setattr(switched._subscriptions, "set_enabled", failing_save)
    with pytest.raises(SessionBackendError):
        await switched.set_subscription(
            SubscriptionsSetParams(
                session_id=switched.session_id, external_key=KEY, enabled=enabled
            )
        )

    assert (await subscription_index().owners())[KEY] == "s1"


@pytest.mark.asyncio
async def test_auto_fix_cannot_be_turned_on_in_an_archived_session(
    tmp_path: Path,
) -> None:
    adapter = _Adapter(tmp_path)
    adapter._metadata = cast(Any, SimpleNamespace(archived_at="2026-11-03"))
    params = SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)

    with pytest.raises(SessionBackendError) as live:
        await adapter.set_subscription(params)
    with pytest.raises(SessionBackendError) as stored:
        await set_stored_subscription(
            adapter._session_dir(),
            params,
            watched=[(KEY, _details())],
            auto_fixable=[KEY],
            archived=True,
        )

    assert live.value.code is ProtocolErrorCode.INVALID_REQUEST
    assert stored.value.code is ProtocolErrorCode.INVALID_REQUEST
    assert adapter._subscriptions.find(KEY) is None


@pytest.mark.asyncio
async def test_auto_fix_turned_off_while_archived_is_not_claimed_on_unarchive(
    tmp_path: Path,
) -> None:
    adapter = await _subscribed(tmp_path)
    await adapter.subscriptions_archive_changed(archived=True)

    await set_stored_subscription(
        adapter._session_dir(),
        SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=False),
        watched=[(KEY, _details())],
        auto_fixable=[KEY],
        archived=True,
    )
    await set_stored_session_archived(adapter._session_dir(), archived=False)

    assert KEY not in await subscription_index().owners()


@pytest.mark.asyncio
async def test_a_fork_starts_with_auto_fix_off(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    await _subscribed(tmp_path)
    fork = _Adapter(tmp_path, "fork")

    await fork.copy_subscriptions_from_fork("s1")
    await fork._evaluate_subscription(KEY, _snapshot())

    [copied] = fork._subscriptions.snapshot()
    assert copied.enabled is False
    assert fork.calls == []


@pytest.mark.asyncio
async def test_a_cleared_session_keeps_auto_fix_and_its_hidden_source_gives_it_up(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    source = await _subscribed(tmp_path)
    replacement = _Adapter(tmp_path, "cleared")

    await replacement.carry_subscriptions_from("s1")
    await source._evaluate_subscription(KEY, _snapshot())
    await replacement._evaluate_subscription(KEY, _snapshot())

    [carried] = replacement._subscriptions.snapshot()
    assert carried.enabled is True
    assert (await subscription_index().owners())[KEY] == "cleared"
    assert "s1" not in await subscription_index().subscribed_sessions()
    assert source.calls == []
    assert [call[0] for call in replacement.calls] == ["start"]


@pytest.mark.asyncio
async def test_an_unsaved_cleared_session_delivers_for_its_source_until_saved(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _subscribed(tmp_path)
    replacement = _Adapter(tmp_path, "cleared")
    saved = False
    monkeypatch.setattr(replacement, "_persists_to_disk", lambda: saved)

    await replacement.carry_subscriptions_from("s1")
    owner_while_unsaved = (await subscription_index().owners())[KEY]
    listed = await replacement.list_subscriptions(cast(Any, None))
    await replacement._evaluate_subscription(KEY, _snapshot())
    saved = True
    await replacement.persist_subscriptions_after_promotion(was_ephemeral=True)

    assert owner_while_unsaved == "s1"
    assert [(item.enabled, item.state) for item in listed.subscriptions] == [
        (True, "active")
    ]
    assert [call[0] for call in replacement.calls] == ["start"]
    assert (await subscription_index().owners())[KEY] == "cleared"
    assert replacement.carried_from is None


@pytest.mark.asyncio
async def test_auto_fix_turned_off_in_an_unsaved_cleared_session_stays_off(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _subscribed(tmp_path)
    replacement = _Adapter(tmp_path, "cleared")
    saved = False
    monkeypatch.setattr(replacement, "_persists_to_disk", lambda: saved)
    await replacement.carry_subscriptions_from("s1")

    await replacement.set_subscription(
        SubscriptionsSetParams(
            session_id=replacement.session_id, external_key=KEY, enabled=False
        )
    )
    owners_while_unsaved = await subscription_index().owners()
    saved = True
    await replacement.persist_subscriptions_after_promotion(was_ephemeral=True)

    assert KEY not in owners_while_unsaved
    assert "s1" not in await subscription_index().subscribed_sessions()
    assert KEY not in await subscription_index().owners()


@pytest.mark.asyncio
async def test_auto_fix_turned_back_on_in_an_unsaved_cleared_session_delivers(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _subscribed(tmp_path)
    replacement = _Adapter(tmp_path, "cleared")
    saved = False
    monkeypatch.setattr(replacement, "_persists_to_disk", lambda: saved)
    await replacement.carry_subscriptions_from("s1")

    for enabled in (False, True):
        await replacement.set_subscription(
            SubscriptionsSetParams(
                session_id=replacement.session_id, external_key=KEY, enabled=enabled
            )
        )
    listed = await replacement.list_subscriptions(cast(Any, None))
    await replacement._evaluate_subscription(KEY, _snapshot())
    saved = True
    await replacement.persist_subscriptions_after_promotion(was_ephemeral=True)

    shown = listed.subscriptions[0]
    assert (shown.enabled, shown.pause_reason) == (True, None)
    assert [call[0] for call in replacement.calls] == ["start"]
    assert (await subscription_index().owners())[KEY] == "cleared"


@pytest.mark.asyncio
async def test_a_source_reopened_while_its_cleared_replacement_is_unsaved_stays_quiet(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _subscribed(tmp_path)
    replacement = _Adapter(tmp_path, "cleared")
    monkeypatch.setattr(replacement, "_persists_to_disk", lambda: False)
    await replacement.carry_subscriptions_from("s1")
    source._carried_elsewhere = lambda: replacement.carried_from == "s1"

    await source._evaluate_subscription(KEY, _snapshot())
    await replacement._evaluate_subscription(KEY, _snapshot())

    assert source.calls == []
    assert [call[0] for call in replacement.calls] == ["start"]


@pytest.mark.asyncio
async def test_a_clear_whose_copy_fails_leaves_the_source_its_pull_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _subscribed(tmp_path)
    replacement = _Adapter(tmp_path, "cleared")

    async def failing_copy(*_args: Any) -> None:
        raise SubscriptionStoreError("disk full")

    monkeypatch.setattr(replacement._subscriptions, "carry_over", failing_copy)
    with pytest.raises(SessionBackendError):
        await replacement.carry_subscriptions_from("s1")

    assert (await subscription_index().owners())[KEY] == "s1"
    assert "s1" in await subscription_index().subscribed_sessions()


@pytest.mark.asyncio
async def test_a_cleared_session_does_not_take_a_pr_its_source_did_not_own(
    tmp_path: Path,
) -> None:
    await _subscribed(tmp_path, "s1")
    await _subscribed(tmp_path, "s2")
    replacement = _Adapter(tmp_path, "cleared")

    await replacement.carry_subscriptions_from("s1")

    [carried] = replacement._subscriptions.snapshot()
    assert carried.enabled is False
    assert (await subscription_index().owners())[KEY] == "s2"


@pytest.mark.asyncio
async def test_turning_auto_fix_on_elsewhere_supersedes_the_first_session(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    first = await _subscribed(tmp_path, "s1")
    second = await _subscribed(tmp_path, "s2")

    await first._evaluate_subscription(KEY, _snapshot())
    await second._evaluate_subscription(KEY, _snapshot())
    listed = await first.list_subscriptions(cast(Any, None))

    assert first.calls == []
    assert [call[0] for call in second.calls] == ["start"]
    shown = listed.subscriptions[0]
    assert (shown.enabled, shown.pause_reason) == (False, "superseded")
    # The first session's own file is left as it was.
    [stored] = read_stored_subscriptions(first._session_dir() / "subscriptions.json")
    assert (stored.state, stored.pause_reason) == ("active", None)
    assert await subscription_index().subscribed_sessions() == {"s2": frozenset({KEY})}


@pytest.mark.asyncio
async def test_when_the_owner_turns_auto_fix_off_nobody_takes_the_pull_request_back(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    first = await _subscribed(tmp_path, "s1")
    second = await _subscribed(tmp_path, "s2")
    await second.set_subscription(
        SubscriptionsSetParams(session_id="s2", external_key=KEY, enabled=False)
    )

    await first._evaluate_subscription(KEY, _snapshot())
    before_restart = first.calls.copy()
    stored_sessions = sorted((tmp_path / "unified").iterdir())
    await subscription_index().rebuild(stored_sessions, scanned=list(stored_sessions))
    restarted = _Adapter(tmp_path, "s1")
    await restarted.restore_subscriptions()
    await restarted._evaluate_subscription(KEY, _snapshot())
    pending = await pending_events(restarted._session_dir(), KEY, _snapshot())
    listed = await restarted.list_subscriptions(cast(Any, None))

    assert before_restart == []
    assert restarted.calls == []
    assert pending == frozenset()
    shown = listed.subscriptions[0]
    assert (shown.enabled, shown.pause_reason) == (False, "superseded")
    assert await subscription_index().owners() == {}


@pytest.mark.asyncio
async def test_auto_fix_needs_the_flag_and_a_known_pull_request(tmp_path: Path) -> None:
    adapter = _Adapter(tmp_path)

    with pytest.raises(SessionBackendError) as unknown:
        await adapter.set_subscription(
            SubscriptionsSetParams(
                session_id="s1", external_key="github.com/o/r/pull/9", enabled=True
            )
        )
    adapter.enabled = False
    with pytest.raises(SessionBackendError) as unavailable:
        await adapter.set_subscription(
            SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
        )
    listed = await adapter.list_subscriptions(cast(Any, None))

    assert unknown.value.code is ProtocolErrorCode.INVALID_PARAMS
    assert unavailable.value.code is ProtocolErrorCode.INVALID_REQUEST
    assert listed.available is False


@pytest.mark.asyncio
async def test_auto_fix_is_off_until_its_experimental_setting_is_on(
    tmp_path: Path,
) -> None:
    adapter = _Adapter(tmp_path)
    adapter.auto_fix = False

    with pytest.raises(SessionBackendError) as unavailable:
        await adapter.set_subscription(
            SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
        )
    listed = await adapter.list_subscriptions(cast(Any, None))

    assert unavailable.value.code is ProtocolErrorCode.INVALID_REQUEST
    assert listed.available is False


@pytest.mark.asyncio
async def test_auto_fix_is_for_vibe_desktop_only(tmp_path: Path) -> None:
    adapter = _Adapter(tmp_path)
    adapter.desktop = False

    with pytest.raises(SessionBackendError) as unavailable:
        await adapter.set_subscription(
            SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
        )
    listed = await adapter.list_subscriptions(cast(Any, None))

    assert unavailable.value.code is ProtocolErrorCode.INVALID_REQUEST
    assert listed.available is False


@pytest.mark.parametrize(
    ("branch", "dirty", "push_url", "expected"),
    [
        pytest.param("fix/login", False, None, True, id="on-branch"),
        pytest.param("main", False, None, False, id="other-branch"),
        pytest.param("fix/login", True, None, False, id="dirty"),
        pytest.param(
            "fix/login",
            False,
            "https://github.com/someone/r.git",
            False,
            id="pushes-to-a-fork",
        ),
        pytest.param(
            "fix/login", False, "git@github-work:o/r.git", True, id="ssh-host-alias"
        ),
        pytest.param(
            "fix/login",
            False,
            "ssh://git@ssh.github.com:443/o/r.git",
            True,
            id="ssh-over-https-port",
        ),
        pytest.param(
            "fix/login", False, "git@gitlab.example:o/r.git", False, id="gitlab-host"
        ),
        pytest.param(
            "fix/login",
            False,
            "https://git.example/o/sub/r.git",
            False,
            id="gitlab-subgroup",
        ),
        pytest.param(
            "fix/login", False, "git@bitbucket.org:o/r.git", False, id="bitbucket"
        ),
    ],
)
def test_the_checkout_guard_reads_the_branch_the_worktree_and_the_push_remote(
    tmp_path: Path, branch: str, dirty: bool, push_url: str | None, expected: bool
) -> None:
    repo = Repo.init(tmp_path, initial_branch=branch)
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    repo.create_remote("origin", "https://github.com/o/r.git")
    if push_url is not None:
        repo.create_remote("fork", push_url)
        repo.config_writer().set_value("remote", "pushDefault", "fork").release()
    (tmp_path / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    if dirty:
        (tmp_path / "file.txt").write_text("changed\n")

    assert (
        subscriptions_module._checkout_matches(
            str(tmp_path), _snapshot(), cast(Any, None)
        )
        is expected
    )


@pytest.mark.asyncio
async def test_a_fork_pull_request_on_a_branch_of_the_same_name_cannot_be_auto_fixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _Adapter(tmp_path, "s1")
    adapter.reads_the_pull_request_cache = True
    fork = replace(_snapshot(), source_repository="someone/r")
    monkeypatch.setattr(
        subscriptions_module,
        "pull_request_cache",
        lambda: SimpleNamespace(
            get=lambda key: SimpleNamespace(snapshot=fork) if key == KEY else None
        ),
    )

    listed = await adapter.list_subscriptions(cast(Any, None))
    with pytest.raises(SessionBackendError) as refused:
        await adapter.set_subscription(
            SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
        )

    assert KEY not in listed.auto_fixable
    assert refused.value.code is ProtocolErrorCode.INVALID_PARAMS


@pytest.mark.asyncio
async def test_a_pull_request_not_read_yet_is_not_offered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _Adapter(tmp_path, "s1")
    adapter.reads_the_pull_request_cache = True
    monkeypatch.setattr(
        subscriptions_module,
        "pull_request_cache",
        lambda: SimpleNamespace(get=lambda _key: None),
    )

    listed = await adapter.list_subscriptions(cast(Any, None))

    assert listed.auto_fixable == []


@pytest.mark.asyncio
async def test_a_pull_request_read_without_its_head_repository_is_not_offered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _Adapter(tmp_path, "s1")
    adapter.reads_the_pull_request_cache = True
    unknown = replace(_snapshot(), source_repository=None)
    monkeypatch.setattr(
        subscriptions_module,
        "pull_request_cache",
        lambda: SimpleNamespace(
            get=lambda key: SimpleNamespace(snapshot=unknown) if key == KEY else None
        ),
    )

    listed = await adapter.list_subscriptions(cast(Any, None))

    assert KEY not in listed.auto_fixable


class _Attachable:
    def __init__(
        self,
        *,
        held: bool,
        host: str = "github.com",
        shown: list[GitHubPullRequestDetails] | None = None,
    ) -> None:
        self.held = held
        self.host = host
        self.shown = [_details()] if shown is None else shown
        self.asked: list[GitHubPullRequestRef] = []

    def watched(self) -> list[tuple[str, GitHubPullRequestDetails]]:
        return [
            (f"github.com/o/r/pull/{details.pull_request_number}", details)
            for details in self.shown
        ]

    async def attach_github_pull_request(
        self,
        ref: GitHubPullRequestRef,
        *,
        attach_missing: bool = True,
        source: str = "attached",
    ) -> tuple[Any, bool]:
        number = ref.number
        self.asked.append(ref)
        if not self.held and not attach_missing:
            raise PullRequestAttachError("This session does not show it")
        if not self.held and all(
            details.pull_request_number != number for details in self.shown
        ):
            self.shown.append(_details(number))
        artifact = SimpleNamespace(
            external_key=f"{self.host}/o/r/pull/{number}",
            external_url=f"https://{self.host}/o/r/pull/{number}",
            details=_details(),
        )
        return artifact, not self.held


class _Cache:
    def __init__(self) -> None:
        self.entries: dict[str, CachedPullRequest] = {}
        self.source_repository = "o/r"
        self.reads: list[str] = []

    def get(self, key: str) -> CachedPullRequest | None:
        return self.entries.get(key)

    def set_subscribed(self, _keys: object) -> None:
        pass

    async def read_now(self, key: str, _details: object) -> None:
        self.reads.append(key)
        self.entries[key] = CachedPullRequest(
            external_key=key,
            snapshot=replace(_snapshot(), source_repository=self.source_repository),
            read_at="T",
            full_read_at="T",
        )


@pytest.fixture
def cache(monkeypatch: pytest.MonkeyPatch) -> _Cache:
    fake = _Cache()
    monkeypatch.setattr(subscriptions_module, "pull_request_cache", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def gh_resolves_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pr_auto_fix_module, "find_cli_binary", lambda _name: "gh")
    monkeypatch.setattr(
        pr_auto_fix_module,
        "resolve_github_pull_request_number",
        lambda _gh, _cwd, number: f"https://github.com/o/r/pull/{number}",
    )


def _attaching(
    tmp_path: Path,
    *,
    held: bool,
    host: str = "github.com",
    shown: list[GitHubPullRequestDetails] | None = None,
) -> _Adapter:
    adapter = _Adapter(tmp_path)
    adapter._artifact_service = cast(
        Any, _Attachable(held=held, host=host, shown=shown)
    )
    return adapter


def _opened_by_user(monkeypatch: pytest.MonkeyPatch, own: bool) -> list[str]:
    asked: list[str] = []

    def authored(pull_request: str, _cwd: object) -> bool:
        asked.append(pull_request)
        return own

    monkeypatch.setattr(subscriptions_module, "authored_by_gh_account", authored)
    return asked


def _checkout_branch_has(monkeypatch: pytest.MonkeyPatch, number: int | None) -> None:
    def resolve(_gh: str, _cwd: str, asked: int | None) -> str:
        if asked is not None:
            return f"https://github.com/o/r/pull/{asked}"
        if number is None:
            raise ForgeSyncError("gh pr view: no pull requests found for branch")
        return f"https://github.com/o/r/pull/{number}"

    monkeypatch.setattr(
        pr_auto_fix_module, "resolve_github_pull_request_number", resolve
    )


@pytest.mark.asyncio
async def test_without_a_pull_request_the_one_the_session_shows_is_turned_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    on_branch: dict[str, bool],
    cache: _Cache,
) -> None:
    adapter = _attaching(tmp_path, held=True)
    asked = _opened_by_user(monkeypatch, True)
    _checkout_branch_has(monkeypatch, 5)

    result = await adapter.set_pr_auto_fix(SetPrAutoFixArgs())

    assert cast(_Attachable, adapter._artifact_service).asked == [
        GitHubPullRequestRef("o", "r", 1)
    ]
    assert asked == ["https://github.com/o/r/pull/1"]
    assert (result.pull_request, result.enabled) == (KEY, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "shown",
    [
        pytest.param([], id="none"),
        pytest.param([_details(1), _details(2)], id="several"),
        pytest.param([_details().model_copy(update={"state": "merged"})], id="merged"),
    ],
)
async def test_without_a_pull_request_the_checkout_s_branch_one_is_used(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    on_branch: dict[str, bool],
    cache: _Cache,
    shown: list[GitHubPullRequestDetails],
) -> None:
    adapter = _attaching(tmp_path, held=False, shown=shown)
    _opened_by_user(monkeypatch, True)
    _checkout_branch_has(monkeypatch, 5)

    await adapter.set_pr_auto_fix(SetPrAutoFixArgs())

    assert cast(_Attachable, adapter._artifact_service).asked == [
        GitHubPullRequestRef("o", "r", 5)
    ]


@pytest.mark.asyncio
async def test_without_a_pull_request_one_merged_since_it_was_shown_is_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    on_branch: dict[str, bool],
    cache: _Cache,
) -> None:
    adapter = _attaching(tmp_path, held=False)
    cache.entries[KEY] = CachedPullRequest(
        external_key=KEY,
        snapshot=replace(_snapshot(), state="merged"),
        read_at="T",
        full_read_at="T",
    )
    _opened_by_user(monkeypatch, True)
    _checkout_branch_has(monkeypatch, 5)

    await adapter.set_pr_auto_fix(SetPrAutoFixArgs())

    assert cast(_Attachable, adapter._artifact_service).asked == [
        GitHubPullRequestRef("o", "r", 5)
    ]


@pytest.mark.asyncio
async def test_a_default_pull_request_someone_else_opened_is_not_turned_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_branch: dict[str, bool]
) -> None:
    adapter = _attaching(tmp_path, held=True)
    _opened_by_user(monkeypatch, False)

    with pytest.raises(PullRequestToolError, match="not opened by the user: pass it"):
        await adapter.set_pr_auto_fix(SetPrAutoFixArgs())

    assert cast(_Attachable, adapter._artifact_service).asked == []
    assert await subscription_index().owners() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("shown", "says"),
    [
        pytest.param([], "shows no open pull request", id="none"),
        pytest.param(
            [_details(1), _details(2)],
            r"shows 2 open pull requests \(https://github.com/o/r/pull/1, "
            r"https://github.com/o/r/pull/2\)",
            id="several",
        ),
    ],
)
async def test_without_a_pull_request_or_one_to_default_to_the_agent_is_asked_for_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    on_branch: dict[str, bool],
    shown: list[GitHubPullRequestDetails],
    says: str,
) -> None:
    adapter = _attaching(tmp_path, held=False, shown=shown)
    _checkout_branch_has(monkeypatch, None)

    with pytest.raises(PullRequestToolError, match=says) as raised:
        await adapter.set_pr_auto_fix(SetPrAutoFixArgs())

    assert "no pull request was found for the checkout's branch" in str(raised.value)
    assert cast(_Attachable, adapter._artifact_service).asked == []


@pytest.mark.asyncio
async def test_turning_auto_fix_off_without_a_pull_request_does_not_check_its_author(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    on_branch: dict[str, bool],
    cache: _Cache,
) -> None:
    adapter = _attaching(tmp_path, held=True)
    await adapter.set_pr_auto_fix(SetPrAutoFixArgs(pull_request="1"))
    asked = _opened_by_user(monkeypatch, False)

    result = await adapter.set_pr_auto_fix(SetPrAutoFixArgs(enabled=False))

    assert result.enabled is False
    assert asked == []
    assert KEY not in await subscription_index().owners()


@pytest.mark.asyncio
async def test_the_agent_attaches_a_pull_request_and_turns_auto_fix_on(
    tmp_path: Path, on_branch: dict[str, bool], cache: _Cache
) -> None:
    adapter = _attaching(tmp_path, held=False)

    result = await adapter.set_pr_auto_fix(SetPrAutoFixArgs(pull_request="#1"))

    assert cast(_Attachable, adapter._artifact_service).asked == [
        GitHubPullRequestRef("o", "r", 1)
    ]
    assert (result.pull_request, result.enabled, result.state, result.attached) == (
        KEY,
        True,
        "active",
        True,
    )
    assert adapter.announced == [KEY]
    assert adapter.watches == 1
    assert (await subscription_index().owners())[KEY] == "s1"
    assert "wakes on its own" in result.message
    assert cache.reads == [KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize("repository", ["fork/r", "o/r"])
async def test_the_agent_hears_why_auto_fix_cannot_be_turned_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cache: _Cache, repository: str
) -> None:
    cache.source_repository = repository
    monkeypatch.setattr(
        subscriptions_module, "_pushed_from_checkout", lambda *_args: set()
    )
    adapter = _attaching(tmp_path, held=False)
    adapter.reads_the_pull_request_cache = True

    with pytest.raises(PullRequestToolError) as refused:
        await adapter.set_pr_auto_fix(SetPrAutoFixArgs(pull_request="1"))

    assert f"does not push `fix/login` to {repository}" in str(refused.value)
    assert "`gh pr checkout`" in str(refused.value)
    assert adapter.announced == [KEY]
    assert await subscription_index().owners() == {}


@pytest.mark.asyncio
async def test_auto_fix_set_by_the_agent_passes_on_where_to_move(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    on_branch: dict[str, bool],
    cache: _Cache,
) -> None:
    on_branch["matches"] = False
    asked: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        subscriptions_module,
        "_move_advice",
        lambda *args: asked.append(args[:3]) or "Move along.",
    )
    adapter = _attaching(tmp_path, held=True)

    result = await adapter.set_pr_auto_fix(
        SetPrAutoFixArgs(pull_request="https://github.com/o/r/pull/1")
    )

    assert cast(_Attachable, adapter._artifact_service).asked == [
        GitHubPullRequestRef("o", "r", 1)
    ]
    assert result.attached is False
    assert adapter.announced == []
    assert asked == [("/repo", "fix/login", "o/r")]
    assert result.message.endswith("which it is not now. Move along.")


@pytest.mark.asyncio
async def test_auto_fix_set_by_the_agent_off_its_checkout_pauses_without_a_turn(
    tmp_path: Path, on_branch: dict[str, bool], cache: _Cache
) -> None:
    on_branch["matches"] = False
    adapter = _attaching(tmp_path, held=True)
    adapter.fake_session.busy = True

    result = await adapter.set_pr_auto_fix(SetPrAutoFixArgs(pull_request="1"))
    await asyncio.gather(*adapter._subscription_tasks)
    adapter.fake_session.busy = False
    await adapter._evaluate_subscription(KEY, _snapshot())

    assert (result.state, result.pause_reason) == ("paused", "checkout_mismatch")
    assert "which it is not now." in result.message
    assert adapter.calls == []


@pytest.mark.asyncio
async def test_auto_fix_set_by_the_agent_whose_pause_fails_to_save_stays_on(
    tmp_path: Path,
    on_branch: dict[str, bool],
    cache: _Cache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    on_branch["matches"] = False
    adapter = _attaching(tmp_path, held=True)

    async def failing_pause(*_args: Any, **_kwargs: Any) -> Any:
        raise SubscriptionStoreError("disk full")

    monkeypatch.setattr(adapter._subscriptions, "pause", failing_pause)

    result = await adapter.set_pr_auto_fix(SetPrAutoFixArgs(pull_request="1"))

    assert (result.enabled, result.state) == (True, "active")
    assert "which it is not now." in result.message


@pytest.mark.asyncio
async def test_the_agent_turns_auto_fix_off(
    tmp_path: Path, on_branch: dict[str, bool], cache: _Cache
) -> None:
    adapter = _attaching(tmp_path, held=True)
    await adapter.set_pr_auto_fix(SetPrAutoFixArgs(pull_request="1"))

    result = await adapter.set_pr_auto_fix(
        SetPrAutoFixArgs(pull_request="1", enabled=False)
    )

    assert result.enabled is False
    assert KEY not in await subscription_index().owners()


@pytest.mark.asyncio
async def test_turning_off_auto_fix_another_session_holds_says_so(
    tmp_path: Path, on_branch: dict[str, bool], cache: _Cache
) -> None:
    adapter = _attaching(tmp_path, held=True)
    await subscription_index().claim("s2", KEY)

    with pytest.raises(PullRequestToolError, match="held by another session"):
        await adapter.set_pr_auto_fix(SetPrAutoFixArgs(pull_request="1", enabled=False))

    assert (await subscription_index().owners())[KEY] == "s2"


@pytest.mark.asyncio
async def test_turning_auto_fix_off_attaches_nothing(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = _attaching(tmp_path, held=False)

    with pytest.raises(PullRequestToolError, match="does not show"):
        await adapter.set_pr_auto_fix(SetPrAutoFixArgs(pull_request="1", enabled=False))

    assert adapter.announced == []
    assert adapter.watches == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("desktop", "pull_request", "error"),
    [
        pytest.param(False, "1", "not available here", id="not-desktop"),
        pytest.param(
            True,
            "https://github.example.com/o/r/pull/1",
            "Only github.com pull requests are supported",
            id="ghe",
        ),
        pytest.param(True, "the login fix", "not a pull request", id="unparsable"),
    ],
)
async def test_the_agent_cannot_set_auto_fix_where_it_cannot_run(
    tmp_path: Path,
    on_branch: dict[str, bool],
    desktop: bool,
    pull_request: str,
    error: str,
) -> None:
    adapter = _attaching(tmp_path, held=False)
    adapter.desktop = desktop

    with pytest.raises(PullRequestToolError, match=error):
        await adapter.set_pr_auto_fix(SetPrAutoFixArgs(pull_request=pull_request))

    assert cast(_Attachable, adapter._artifact_service).asked == []
    assert adapter.announced == []
    assert await subscription_index().owners() == {}


def _committed_repo(
    path: Path, branch: str = "main", origin: str = "git@github.com:o/r.git"
) -> Repo:
    repo = Repo.init(path, initial_branch=branch)
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    repo.create_remote("origin", origin)
    (path / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    return repo


_MOVE = "`enter_worktree` and branch `fix/login`"


@pytest.mark.parametrize(
    ("origin", "push_to_fork", "setup", "repository", "advice"),
    [
        pytest.param("o/r", False, "none", "o/r", _MOVE, id="move"),
        pytest.param(
            "o/r", False, "dirty", "o/r", "commit or stash", id="dirty-on-the-branch"
        ),
        pytest.param(
            "o/r", False, "elsewhere", "o/r", "is checked out at", id="other-worktree"
        ),
        pytest.param(
            "o/r", False, "none", "fork/r", "`gh pr checkout`", id="fork-not-origin"
        ),
        pytest.param("fork/r", False, "none", "fork/r", _MOVE, id="fork-is-origin"),
        pytest.param(
            "o/r",
            True,
            "dirty",
            "me/r",
            "commit or stash",
            id="pushes-to-the-fork-dirty-on-the-branch",
        ),
        pytest.param(
            "o/r", True, "local", "me/r", _MOVE, id="pushes-to-the-fork-local-branch"
        ),
        pytest.param(
            "x/y",
            False,
            "local",
            "o/r",
            "`gh pr checkout`",
            id="another-repository-local-branch",
        ),
        pytest.param(
            "x/y",
            False,
            "clean",
            "o/r",
            "`gh pr checkout`",
            id="another-repository-on-the-branch",
        ),
        pytest.param(
            "x/y",
            False,
            "dirty",
            "o/r",
            "`gh pr checkout`",
            id="another-repository-dirty-on-the-branch",
        ),
        pytest.param(
            "o/r",
            True,
            "none",
            "me/r",
            "`gh pr checkout`",
            id="pushes-to-the-fork-no-local-branch",
        ),
    ],
)
def test_the_agent_hears_a_move_that_lets_auto_fix_act(
    tmp_path: Path,
    origin: str,
    push_to_fork: bool,
    setup: str,
    repository: str,
    advice: str,
) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    repo = _committed_repo(checkout, origin=f"git@github.com:{origin}.git")
    if push_to_fork:
        repo.create_remote("mine", "git@github.com:me/r.git")
        repo.config_writer().set_value("remote", "pushDefault", "mine").release()
    if setup in ("dirty", "clean"):
        repo.git.checkout("-b", "fix/login")
    if setup == "dirty":
        (checkout / "file.txt").write_text("changed\n")
    if setup == "local":
        repo.git.branch("fix/login")
    if setup == "elsewhere":
        repo.git.worktree("add", "-b", "fix/login", str(tmp_path / "other"))

    message = subscriptions_module._move_advice(
        str(checkout), "fix/login", repository, cast(Any, None)
    )

    assert advice in message
    if advice != _MOVE:
        assert "`enter_worktree` and branch" not in message


def test_a_session_asked_to_reach_the_checkout_hears_to_move_itself(
    tmp_path: Path,
) -> None:
    _committed_repo(tmp_path)

    message = subscriptions_module._move_advice(
        str(tmp_path), "fix/login", "o/r", cast(Any, None), moves_itself=True
    )

    assert message == (
        "Move there with `enter_worktree` and branch `fix/login`, then tell the user."
    )


@pytest.mark.asyncio
async def test_the_agent_attaches_a_pull_request_and_archives_once_it_merges(
    tmp_path: Path, cache: _Cache
) -> None:
    adapter = _attaching(tmp_path, held=False)

    result = await adapter.set_pr_archive_on_merge(
        SetPrArchiveOnMergeArgs(pull_request="#1")
    )

    assert (result.pull_request, result.archive_on_merge, result.attached) == (
        KEY,
        True,
        True,
    )
    assert adapter.announced == [KEY]
    assert adapter.watches == 1
    listed = await adapter.list_subscriptions(cast(Any, None))
    assert [(item.archive_on_merge, item.enabled) for item in listed.subscriptions] == [
        (True, False)
    ]
    await adapter._evaluate_archive(KEY, "merged")
    assert adapter.archived_after_merge == 1


@pytest.mark.asyncio
async def test_the_agent_turns_archive_after_merge_off(
    tmp_path: Path, cache: _Cache
) -> None:
    adapter = _attaching(tmp_path, held=True)
    await adapter.set_pr_archive_on_merge(SetPrArchiveOnMergeArgs(pull_request="1"))

    result = await adapter.set_pr_archive_on_merge(
        SetPrArchiveOnMergeArgs(pull_request="1", enabled=False)
    )

    assert result.archive_on_merge is False
    listed = await adapter.list_subscriptions(cast(Any, None))
    assert [item.archive_on_merge for item in listed.subscriptions] == [False]
    await adapter._evaluate_archive(KEY, "merged")
    assert adapter.archived_after_merge == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["merged", "closed"])
async def test_the_agent_cannot_wait_for_a_pull_request_that_already_ended(
    tmp_path: Path, cache: _Cache, state: Literal["merged", "closed"]
) -> None:
    cache.entries[KEY] = _cached(KEY, state)
    adapter = _attaching(tmp_path, held=True)

    with pytest.raises(PullRequestToolError, match=f"already {state}"):
        await adapter.set_pr_archive_on_merge(SetPrArchiveOnMergeArgs(pull_request="1"))

    listed = await adapter.list_subscriptions(cast(Any, None))
    assert listed.subscriptions == []
    assert adapter.archived_after_merge == 0


@pytest.mark.asyncio
async def test_the_agent_hears_the_switch_stays_on_once_its_pull_request_merged(
    tmp_path: Path, cache: _Cache
) -> None:
    adapter = _attaching(tmp_path, held=True)
    await adapter.set_pr_archive_on_merge(SetPrArchiveOnMergeArgs(pull_request="1"))
    cache.entries[KEY] = _cached(KEY, "merged")

    result = await adapter.set_pr_archive_on_merge(
        SetPrArchiveOnMergeArgs(pull_request="1")
    )

    assert result.archive_on_merge is True


@pytest.mark.asyncio
async def test_without_a_pull_request_archive_after_merge_is_set_on_the_session_s_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cache: _Cache
) -> None:
    adapter = _attaching(tmp_path, held=True)
    asked = _opened_by_user(monkeypatch, False)

    result = await adapter.set_pr_archive_on_merge(SetPrArchiveOnMergeArgs())

    assert cast(_Attachable, adapter._artifact_service).asked == [
        GitHubPullRequestRef("o", "r", 1)
    ]
    assert (result.pull_request, result.archive_on_merge) == (KEY, True)
    assert asked == []


@pytest.mark.asyncio
async def test_without_a_pull_request_archive_after_merge_is_turned_off_where_it_is_on(
    tmp_path: Path, cache: _Cache
) -> None:
    adapter = _attaching(tmp_path, held=True, shown=[_details(1), _details(2)])
    await adapter.set_pr_archive_on_merge(SetPrArchiveOnMergeArgs(pull_request="2"))
    cache.entries[KEY2] = _cached(KEY2, "merged")

    result = await adapter.set_pr_archive_on_merge(
        SetPrArchiveOnMergeArgs(enabled=False)
    )

    assert (result.pull_request, result.archive_on_merge) == (KEY2, False)


@pytest.mark.asyncio
async def test_without_a_pull_request_turning_off_skips_another_host_s_pull_request(
    tmp_path: Path, cache: _Cache
) -> None:
    enterprise = _details(2).model_copy(update={"repo_host": "github.example.com"})
    adapter = _attaching(tmp_path, held=True, shown=[_details(1), enterprise])
    for key in (KEY, KEY2):
        await adapter.set_subscription(
            SubscriptionsSetParams(
                session_id="s1", external_key=key, archive_on_merge=True
            )
        )

    result = await adapter.set_pr_archive_on_merge(
        SetPrArchiveOnMergeArgs(enabled=False)
    )

    assert (result.pull_request, result.archive_on_merge) == (KEY, False)
    assert cast(_Attachable, adapter._artifact_service).asked == [
        GitHubPullRequestRef("o", "r", 1)
    ]


@pytest.mark.asyncio
async def test_without_a_pull_request_turning_off_several_asks_which(
    tmp_path: Path, cache: _Cache
) -> None:
    adapter = _attaching(tmp_path, held=True, shown=[_details(1), _details(2)])
    await adapter.set_pr_archive_on_merge(SetPrArchiveOnMergeArgs(pull_request="1"))
    await adapter.set_pr_archive_on_merge(SetPrArchiveOnMergeArgs(pull_request="2"))
    cache.entries[KEY2] = _cached(KEY2, "merged")

    with pytest.raises(PullRequestToolError, match="pass the one to turn off"):
        await adapter.set_pr_archive_on_merge(SetPrArchiveOnMergeArgs(enabled=False))

    listed = await adapter.list_subscriptions(cast(Any, None))
    assert [item.archive_on_merge for item in listed.subscriptions] == [True, True]
    assert adapter.archived_after_merge == 0


@pytest.mark.asyncio
async def test_archive_after_merge_stays_off_when_github_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cache: _Cache
) -> None:
    async def unreadable(_key: str, _details: object) -> None:
        raise ForgeSyncError("gh is signed out")

    monkeypatch.setattr(cache, "read_now", unreadable)
    adapter = _attaching(tmp_path, held=True)

    with pytest.raises(PullRequestToolError, match="Could not read"):
        await adapter.set_pr_archive_on_merge(SetPrArchiveOnMergeArgs(pull_request="1"))

    listed = await adapter.list_subscriptions(cast(Any, None))
    assert listed.subscriptions == []


@pytest.mark.asyncio
async def test_the_agent_cannot_set_archive_after_merge_outside_desktop(
    tmp_path: Path,
) -> None:
    adapter = _attaching(tmp_path, held=False)
    adapter.desktop = False

    with pytest.raises(PullRequestToolError, match="not available here"):
        await adapter.set_pr_archive_on_merge(SetPrArchiveOnMergeArgs(pull_request="1"))

    assert cast(_Attachable, adapter._artifact_service).asked == []


def test_the_client_projection_reduces_subscriptions_updated() -> None:
    projection = ClientProjection(
        PublicSessionState(
            event_id=0,
            session=PublicSession(
                id="s1", status=IdleSessionStatus(), created_at=1, updated_at=1
            ),
            history=[],
            turns=[],
            active_callbacks=[],
        )
    )
    params = SubscriptionsUpdatedParams(
        event_id=1,
        session_id="s1",
        emitted_at=1,
        available=True,
        subscriptions=[
            PublicSubscription(external_key=KEY, enabled=True, state="active")
        ],
    )

    event = projection.consume(
        Notification(
            method="subscriptions/updated",
            params=params.model_dump(mode="json", by_alias=True),
        )
    )

    assert isinstance(event, SubscriptionsUpdated)
    assert event.available is True
    assert event.subscriptions[0].external_key == KEY
    assert projection.last_event_id == 1


def _read(session_id: str, snapshot: PullRequestSnapshot, key: str = KEY) -> Read:
    return Read(
        session_id=session_id,
        entry=CachedPullRequest(
            external_key=key, snapshot=snapshot, read_at="T", full_read_at="T"
        ),
        changed=False,
        local=True,
    )


@pytest.mark.asyncio
async def test_a_stored_session_its_project_opts_out_of_is_not_watched(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    await _subscribed(tmp_path, "s1")
    unwatched: list[str] = []
    attention = SubscriptionAttention(
        lambda _method, _params: None,
        loaded=lambda _session_id: False,
        clock=lambda: 0.0,
    )

    await attention.scan(
        str(tmp_path), lambda _session_id: asyncio.sleep(0, False), unwatched.append
    )

    assert attention._sessions == {}
    assert unwatched == ["s1"]


@pytest.mark.asyncio
async def test_a_stored_session_with_new_events_asks_for_attention_once(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    await _subscribed(tmp_path, "s1")
    asked: list[str] = []
    attention = SubscriptionAttention(
        lambda _method, params: asked.append(params.session_id),
        loaded=lambda _session_id: False,
        clock=lambda: 0.0,
    )
    await attention.scan(
        str(tmp_path),
        lambda _session_id: asyncio.sleep(0, True),
        lambda _session_id: None,
    )

    for snapshot in (_snapshot(), _snapshot(), _snapshot(failing=("lint", "test"))):
        attention.read(_read("s1", snapshot))
        for task in list(attention._tasks):
            await task

    assert asked == ["s1", "s1"]


@pytest.mark.asyncio
async def test_attention_for_the_same_events_backs_off(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    await _subscribed(tmp_path, "s1")
    asked: list[float] = []
    now = [0.0]
    attention = SubscriptionAttention(
        lambda _method, _params: asked.append(now[0]),
        loaded=lambda _session_id: False,
        clock=lambda: now[0],
    )
    await attention.scan(
        str(tmp_path),
        lambda _session_id: asyncio.sleep(0, True),
        lambda _session_id: None,
    )

    for minute in range(0, 120, 5):
        now[0] = minute * 60.0
        attention.read(_read("s1", _snapshot()))
        for task in list(attention._tasks):
            await task

    assert [at / 60 for at in asked] == [0, 5, 15, 35, 75]


@pytest.mark.asyncio
async def test_attention_keeps_backing_off_while_a_session_loads_and_is_released(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    await _subscribed(tmp_path, "s1")
    asked: list[float] = []
    now = [0.0]
    loaded = [False]
    attention = SubscriptionAttention(
        lambda _method, _params: asked.append(now[0]),
        loaded=lambda _session_id: loaded[0],
        clock=lambda: now[0],
    )

    async def scan() -> None:
        await attention.scan(
            str(tmp_path),
            lambda _session_id: asyncio.sleep(0, True),
            lambda _session_id: None,
        )

    async def read_at(minute: int) -> None:
        now[0] = minute * 60.0
        attention.read(_read("s1", _snapshot()))
        for task in list(attention._tasks):
            await task

    await scan()
    await read_at(0)
    loaded[0] = True
    await scan()
    loaded[0] = False
    await scan()
    await read_at(6)

    assert asked == [0.0, 360.0]
    await read_at(12)
    assert asked == [0.0, 360.0]


async def _attention_asked(
    tmp_path: Path, session_id: str, *, loaded: bool
) -> list[str]:
    asked: list[str] = []
    attention = SubscriptionAttention(
        lambda _method, params: asked.append(params.session_id),
        loaded=lambda _session_id: loaded,
    )
    await attention.scan(
        str(tmp_path),
        lambda _session_id: asyncio.sleep(0, True),
        lambda _session_id: None,
    )
    attention.read(_read(session_id, _snapshot()))
    for task in list(attention._tasks):
        await task
    return asked


@pytest.mark.asyncio
async def test_attention_backs_off_per_pull_request(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path, "s1")
    adapter._artifact_service = cast(
        Any, SimpleNamespace(watched=lambda: [(KEY, _details()), (KEY2, _details(2))])
    )
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY2, enabled=True)
    )
    asked: list[float] = []
    now = [0.0]
    attention = SubscriptionAttention(
        lambda _method, _params: asked.append(now[0]),
        loaded=lambda _session_id: False,
        clock=lambda: now[0],
    )
    await attention.scan(
        str(tmp_path),
        lambda _session_id: asyncio.sleep(0, True),
        lambda _session_id: None,
    )

    for at, key, failing in (
        (0.0, KEY, "lint"),
        (0.0, KEY2, "test"),
        (60.0, KEY, "lint"),
    ):
        now[0] = at
        attention.read(_read("s1", _snapshot(failing=(failing,)), key))
        for task in list(attention._tasks):
            await task

    assert asked == [0.0, 0.0]


@pytest.mark.asyncio
async def test_a_session_that_leaves_the_index_is_unwatched(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path, "s1")
    unwatched: list[str] = []
    attention = SubscriptionAttention(
        lambda _method, _params: None, loaded=lambda _session_id: False
    )
    await attention.scan(
        str(tmp_path), lambda _session_id: asyncio.sleep(0, True), unwatched.append
    )
    after_first_scan = unwatched.copy()
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=False)
    )

    await attention.scan(
        str(tmp_path), lambda _session_id: asyncio.sleep(0, True), unwatched.append
    )

    assert after_first_scan == []
    assert unwatched == ["s1"]


@pytest.mark.asyncio
async def test_attention_skips_a_loaded_session(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    await _subscribed(tmp_path, "s1")

    assert await _attention_asked(tmp_path, "s1", loaded=True) == []
    assert await _attention_asked(tmp_path, "s1", loaded=False) == ["s1"]


@pytest.mark.asyncio
async def test_attention_skips_a_session_that_switched_auto_fix_off(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path, "s1")
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=False)
    )

    assert await _attention_asked(tmp_path, "s1", loaded=False) == []


@pytest.mark.asyncio
async def test_pending_events_leave_out_handled_and_untrusted_events(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path, "s1")
    await adapter._evaluate_subscription(KEY, _snapshot())

    pending = await pending_events(
        adapter._session_dir(),
        KEY,
        _snapshot(
            conflicting=True, comments=(_comment(1, "NONE"), _comment(2, "MEMBER"))
        ),
    )

    assert pending == {"conflicting:abc123", "review_comment:2"}


def _logging_config(*, enabled: bool) -> Any:
    return SimpleNamespace(session_logging=SimpleNamespace(enabled=enabled))


async def _watch_subscribed(host: SimpleNamespace, attention: object) -> None:
    host._scan_subscribed_sessions = partial(
        UnifiedHarnessBackendHostAdapter._scan_subscribed_sessions, cast(Any, host)
    )
    await UnifiedHarnessBackendHostAdapter._watch_subscribed_sessions(
        cast(Any, host), cast(Any, attention)
    )


@pytest.mark.asyncio
async def test_the_watch_waits_for_a_desktop_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_rebuild(_storage_root: str) -> None:
        return None

    monkeypatch.setattr(adapter_module, "_SUBSCRIBED_SESSIONS_SCAN_SECONDS", 0)
    available = iter([False, True])
    calls: list[str] = []

    class _Attention:
        def stop_watching(self, _unwatch: object) -> None:
            calls.append("stop")

        async def scan(
            self, _storage_root: str, _watch: object, _unwatch: object
        ) -> None:
            calls.append("scan")
            raise asyncio.CancelledError

    async def read_context(_options: object) -> Any:
        return SimpleNamespace(
            storage_root="/store", config=_logging_config(enabled=True)
        )

    host = SimpleNamespace(
        _read_context=read_context,
        _launched_from_desktop=lambda: next(available),
        _unwatch_subscribed=lambda _session_id: None,
        _subscription_index_rebuild=SimpleNamespace(rebuild_once=no_rebuild),
    )

    with pytest.raises(asyncio.CancelledError):
        await _watch_subscribed(host, _Attention())

    assert calls == ["stop", "scan"]


@pytest.mark.asyncio
async def test_a_failed_scan_does_not_end_the_watch_of_subscribed_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_rebuild(_storage_root: str) -> None:
        return None

    monkeypatch.setattr(adapter_module, "_SUBSCRIBED_SESSIONS_SCAN_SECONDS", 0)
    scans: list[str] = []

    class _Attention:
        async def scan(
            self, storage_root: str, _watch: object, _unwatch: object
        ) -> None:
            scans.append(storage_root)
            if len(scans) == 1:
                raise OSError("index unreadable")
            if len(scans) == 3:
                raise asyncio.CancelledError

    async def read_context(_options: object) -> Any:
        return SimpleNamespace(
            storage_root="/store", config=_logging_config(enabled=True)
        )

    host = SimpleNamespace(
        _read_context=read_context,
        _launched_from_desktop=lambda: True,
        _unwatch_subscribed=lambda _session_id: None,
        _subscription_index_rebuild=SimpleNamespace(rebuild_once=no_rebuild),
    )

    with pytest.raises(asyncio.CancelledError):
        await _watch_subscribed(host, _Attention())

    assert scans == ["/store"] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime", "available"), [("local", True), ("target", True), ("future", False)]
)
async def test_an_unloaded_session_offers_auto_fix_on_the_runtimes_vibe_opens(
    tmp_path: Path, runtime: str, available: bool
) -> None:
    session_dir = tmp_path / "unified" / "s1"
    session_dir.mkdir(parents=True)
    (session_dir / "meta.json").write_text(json.dumps({"runtime": runtime}))
    host = SimpleNamespace(_auto_fix_available=lambda context: True)

    offered = await UnifiedHarnessBackendHostAdapter._stored_auto_fix_available(
        cast(Any, host), cast(Any, SimpleNamespace(storage_root=str(tmp_path))), "s1"
    )

    assert offered is available


@pytest.mark.asyncio
async def test_a_throwaway_storage_root_leaves_the_index_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rebuilds: list[str] = []

    async def rebuild(storage_root: str) -> None:
        rebuilds.append(storage_root)

    async def read_context(_options: object) -> Any:
        return SimpleNamespace(
            storage_root="/tmp/x", config=_logging_config(enabled=False)
        )

    host = SimpleNamespace(
        _read_context=read_context,
        _launched_from_desktop=lambda: True,
        _unwatch_subscribed=lambda _session_id: None,
        _subscription_index_rebuild=SimpleNamespace(rebuild_once=rebuild),
    )

    await _watch_subscribed(host, None)

    assert rebuilds == []


@pytest.mark.asyncio
async def test_a_failed_first_index_rebuild_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rebuilds: list[str] = []

    async def rebuild(storage_root: str) -> None:
        rebuilds.append(storage_root)
        if len(rebuilds) == 1:
            raise OSError("index locked")

    monkeypatch.setattr(adapter_module, "_SUBSCRIBED_SESSIONS_SCAN_SECONDS", 0)
    scans: list[str] = []

    class _Attention:
        async def scan(
            self, storage_root: str, _watch: object, _unwatch: object
        ) -> None:
            scans.append(storage_root)
            raise asyncio.CancelledError

    async def read_context(_options: object) -> Any:
        return SimpleNamespace(
            storage_root="/store", config=_logging_config(enabled=True)
        )

    host = SimpleNamespace(
        _read_context=read_context,
        _launched_from_desktop=lambda: True,
        _unwatch_subscribed=lambda _session_id: None,
        _subscription_index_rebuild=SimpleNamespace(rebuild_once=rebuild),
    )

    with pytest.raises(asyncio.CancelledError):
        await _watch_subscribed(host, _Attention())

    assert rebuilds == ["/store", "/store"]
    assert scans == ["/store"]


def _closed_as(state: Literal["merged", "closed"]) -> PullRequestSnapshot:
    return replace(_snapshot(failing=()), state=state)


def _cached(key: str, state: Literal["open", "merged", "closed"]) -> CachedPullRequest:
    snapshot = replace(_snapshot(failing=()), state=state)
    return CachedPullRequest(
        external_key=key, snapshot=snapshot, read_at="T", full_read_at="T"
    )


class _ArchivingAdapter(_Adapter):
    def __init__(self, storage_root: Path, session_id: str = "s1") -> None:
        super().__init__(storage_root, session_id)
        self._artifact_service = cast(
            Any,
            SimpleNamespace(watched=lambda: [(KEY, _details()), (KEY2, _details(2))]),
        )

    async def check(self, *keys: str) -> None:
        for key in keys:
            await self.set_subscription(
                SubscriptionsSetParams(
                    session_id=self.session_id, external_key=key, archive_on_merge=True
                )
            )
        self.notified.clear()

    async def read(self, key: str, state: Literal["merged", "closed"]) -> None:
        await self._evaluate_archive(key, state)


@pytest.mark.asyncio
async def test_an_idle_clean_session_archives_once_its_checked_pr_merges(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY)

    await adapter.read(KEY, "merged")
    await adapter.read(KEY, "merged")

    assert adapter.archived_after_merge == 1
    [stored] = read_stored_subscriptions(
        tmp_path / "unified" / "s1" / "subscriptions.json"
    )
    assert stored.archive_on_merge is None
    assert stored.enabled is False


@pytest.mark.asyncio
async def test_an_archive_after_merge_tells_clients_once(tmp_path: Path) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY)

    await adapter.read(KEY, "merged")
    await adapter.read(KEY, "merged")

    told = [
        params.archived_after_merge
        for method, params in adapter.notified
        if method == "subscriptions/updated"
    ]
    assert told.count(True) == 1


@pytest.mark.asyncio
async def test_two_checked_prs_archive_only_after_the_second_merges(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY, KEY2)

    await adapter.read(KEY, "merged")
    assert adapter.archived_after_merge == 0

    await adapter.read(KEY2, "merged")
    assert adapter.archived_after_merge == 1


@pytest.mark.asyncio
async def test_a_checked_pr_closed_without_merging_cancels_the_archive(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY, KEY2)

    await adapter.read(KEY, "closed")
    await adapter.read(KEY2, "merged")

    assert adapter.archived_after_merge == 0


@pytest.mark.asyncio
async def test_a_working_session_waits_and_archives_once_it_is_idle(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY)
    adapter.working = True

    await adapter.read(KEY, "merged")
    assert adapter.archived_after_merge == 0

    adapter.working = False
    await adapter.read(KEY, "merged")
    assert adapter.archived_after_merge == 1


@pytest.mark.asyncio
async def test_a_merged_session_archives_once_its_stopped_turn_ends(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY)
    adapter.working = True
    await adapter.read(KEY, "merged")

    adapter.working = False
    await adapter._after_turn(completed=False)

    assert adapter.archived_after_merge == 1


@pytest.mark.asyncio
async def test_an_archive_the_runner_refuses_is_tried_again_on_the_next_check(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY)
    adapter.archive_answers = [False]

    await adapter.read(KEY, "merged")
    listed = await adapter.list_subscriptions(cast(Any, None))
    assert [item.archive_on_merge for item in listed.subscriptions] == [True]

    await adapter.read(KEY, "merged")
    assert adapter.archived_after_merge == 2
    listed = await adapter.list_subscriptions(cast(Any, None))
    assert [item.archive_on_merge for item in listed.subscriptions] == [False]


@pytest.mark.asyncio
async def test_a_manual_archive_unchecks_and_unarchiving_never_rearchives(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY)
    adapter.working = True
    await adapter.read(KEY, "merged")
    adapter.working = False

    await adapter.subscriptions_archive_changed(archived=True)
    await adapter.subscriptions_archive_changed(archived=False)
    await adapter.read(KEY, "merged")

    assert adapter.archived_after_merge == 0
    listed = await adapter.list_subscriptions(cast(Any, None))
    assert [item.archive_on_merge for item in listed.subscriptions] == [False]


@pytest.mark.asyncio
async def test_a_session_archived_before_its_pr_merged_stays_once_restored(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY)
    adapter._metadata = cast(Any, SimpleNamespace(archived_at="2026-11-03"))
    await adapter.subscriptions_archive_changed(archived=True)
    await adapter.read(KEY, "merged")

    adapter._metadata = cast(Any, SimpleNamespace(archived_at=None))
    await adapter.subscriptions_archive_changed(archived=False)
    await adapter.read(KEY, "merged")

    assert adapter.archived_after_merge == 0


@pytest.mark.asyncio
async def test_checking_a_pr_again_after_its_archive_archives_again(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY)
    await adapter.read(KEY, "merged")
    adapter._metadata = cast(Any, SimpleNamespace(archived_at=None))
    await adapter.subscriptions_archive_changed(archived=False)

    await adapter.check(KEY)
    await adapter.read(KEY, "merged")

    assert adapter.archived_after_merge == 2


@pytest.mark.asyncio
async def test_unchecking_the_closed_pr_archives_on_the_merged_ones(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY, KEY2)
    await adapter.read(KEY, "closed")
    await adapter.read(KEY2, "merged")

    await adapter.set_subscription(
        SubscriptionsSetParams(
            session_id="s1", external_key=KEY, archive_on_merge=False
        )
    )
    await asyncio.gather(*adapter._subscription_tasks)
    await adapter.read(KEY2, "merged")

    assert adapter.archived_after_merge == 1


@pytest.mark.asyncio
async def test_a_rewound_session_waits_for_the_merge_and_its_hidden_source_does_not(
    tmp_path: Path,
) -> None:
    source = _ArchivingAdapter(tmp_path)
    await source.check(KEY)
    replacement = _ArchivingAdapter(tmp_path, "cleared")

    await replacement.carry_subscriptions_from("s1")
    await source.give_up_archive_on_merge()

    index = subscription_index()
    assert set(await index.subscribed_sessions()) == {"cleared"}
    folders = [source._session_dir(), replacement._session_dir()]
    await index.rebuild(folders, scanned=folders)
    assert set(await index.subscribed_sessions()) == {"cleared"}
    assert (
        await pending_events(source._session_dir(), KEY, _closed_as("merged"))
        == frozenset()
    )

    await source.read(KEY, "merged")
    await replacement.read(KEY, "merged")
    assert source.archived_after_merge == 0
    assert replacement.archived_after_merge == 1


@pytest.mark.asyncio
async def test_a_cleared_session_takes_the_switch_over_at_its_first_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _ArchivingAdapter(tmp_path)
    await source.check(KEY)
    replacement = _ArchivingAdapter(tmp_path, "cleared")
    saved = False
    monkeypatch.setattr(replacement, "_persists_to_disk", lambda: saved)
    source_file = source._session_dir() / "subscriptions.json"

    await replacement.carry_subscriptions_from("s1")
    source._carried_elsewhere = lambda: True
    await source.read(KEY, "merged")
    [while_unsaved] = read_stored_subscriptions(source_file)
    saved = True
    await replacement.persist_subscriptions_after_promotion(was_ephemeral=True)
    [once_saved] = read_stored_subscriptions(source_file)

    assert source.archived_after_merge == 0
    assert while_unsaved.archive_on_merge is not None
    assert once_saved.archive_on_merge is None
    assert set(await subscription_index().subscribed_sessions()) == {"cleared"}
    await replacement.read(KEY, "merged")
    assert replacement.archived_after_merge == 1


@pytest.mark.asyncio
async def test_a_source_reopened_after_its_replacement_was_saved_drops_its_switch(
    tmp_path: Path,
) -> None:
    source = _ArchivingAdapter(tmp_path)
    await source.check(KEY)
    source.cleared_into_saved = True

    await source.read(KEY, "merged")

    assert source.archived_after_merge == 0
    [stored] = read_stored_subscriptions(source._session_dir() / "subscriptions.json")
    assert stored.archive_on_merge is None


@pytest.mark.asyncio
async def test_a_clear_during_the_wait_keeps_the_source_from_archiving(
    tmp_path: Path,
) -> None:
    source = _ArchivingAdapter(tmp_path)
    await source.check(KEY)
    source.settled = asyncio.Event()
    deciding = asyncio.create_task(source.read(KEY, "merged"))
    while not source._archiving_after_merge:
        await asyncio.sleep(0)

    source._carried_elsewhere = lambda: True
    source.settled.set()
    await deciding

    assert source.archived_after_merge == 0


@pytest.mark.asyncio
async def test_archive_on_merge_is_off_without_auto_fix_availability(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY)
    adapter.auto_fix = False

    await adapter.read(KEY, "merged")

    assert adapter.archived_after_merge == 0


@pytest.mark.asyncio
async def test_a_read_spawns_the_archive_check_for_finished_prs_only(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY)

    adapter.subscription_read(_cached(KEY, "open"))
    assert not adapter._subscription_tasks
    adapter.subscription_read(_cached(KEY, "merged"))
    await asyncio.gather(*adapter._subscription_tasks)

    assert adapter.archived_after_merge == 1


@pytest.mark.asyncio
async def test_archive_on_merge_is_not_claimed_and_does_not_read_activity(
    tmp_path: Path,
) -> None:
    owner = await _subscribed(tmp_path, "owner")
    waiter = _ArchivingAdapter(tmp_path, "waiter")
    await waiter.check(KEY)

    index = subscription_index()
    assert (await index.owners())[KEY] == owner.session_id
    assert (await index.subscribed_sessions())["waiter"] == frozenset({KEY})
    await index.update("owner", [])
    assert await index.subscribed_external_keys() == frozenset()


@pytest.mark.asyncio
async def test_a_stored_session_asks_attention_until_its_merge_is_recorded(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY, KEY2)
    session_dir = tmp_path / "unified" / "s1"

    assert await pending_events(session_dir, KEY, _closed_as("merged")) == {
        "archive_on_merge:merged"
    }
    await adapter.read(KEY, "merged")
    assert await pending_events(session_dir, KEY, _closed_as("merged")) == frozenset()

    await adapter._subscriptions.record_pull_request_state(
        _subscription_id_of(adapter, KEY2), "merged"
    )
    assert await pending_events(session_dir, KEY, _closed_as("merged")) == {
        "archive_on_merge:due"
    }


def _subscription_id_of(adapter: _Adapter, key: str) -> str:
    subscription = adapter._subscriptions.find(key)
    assert subscription is not None
    return subscription.id


@pytest.mark.asyncio
async def test_a_stored_session_can_be_checked_for_archive_on_merge(
    tmp_path: Path,
) -> None:
    session_dir = tmp_path / "unified" / "s1"

    response = await set_stored_subscription(
        session_dir,
        SubscriptionsSetParams(
            session_id="s1", external_key=KEY, archive_on_merge=True
        ),
        watched=[(KEY, _details())],
        auto_fixable=[],
        archived=False,
    )

    assert response.subscription.archive_on_merge is True
    assert response.subscription.enabled is False
    assert (await subscription_index().subscribed_sessions())["s1"] == frozenset({KEY})
    with pytest.raises(SessionBackendError):
        await set_stored_subscription(
            session_dir,
            SubscriptionsSetParams(
                session_id="s1", external_key=KEY, archive_on_merge=True
            ),
            watched=[(KEY, _details())],
            auto_fixable=[],
            archived=True,
        )


@pytest.mark.asyncio
async def test_archiving_a_stored_session_unchecks_it(tmp_path: Path) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY)
    adapter.working = True
    await adapter.read(KEY, "merged")
    session_dir = tmp_path / "unified" / "s1"

    await stored_module.clear_stored_archive_on_merge(session_dir)
    await set_stored_session_archived(session_dir, archived=True)
    await set_stored_session_archived(session_dir, archived=False)

    listed = await stored_module.list_stored_subscriptions(
        session_dir, available=True, auto_fixable=[]
    )
    assert [item.archive_on_merge for item in listed.subscriptions] == [False]
    assert "s1" not in await subscription_index().subscribed_sessions()


def test_the_scan_lists_every_session_and_the_unarchived_subscribed_ones(
    tmp_path: Path,
) -> None:
    unified = tmp_path / "unified"
    for name in ("plain", "subscribed", "archived"):
        (unified / name).mkdir(parents=True)
    (unified / "subscribed" / "subscriptions.json").write_text("{}")
    (unified / "archived" / "subscriptions.json").write_text("{}")
    (unified / "archived" / "meta.json").write_text(
        json.dumps({
            "session_id": "archived",
            "start_time": "2026-11-03T10:00:00+00:00",
            "end_time": None,
            "git_commit": None,
            "git_branch": None,
            "environment": {},
            "username": "dev",
            "archived_at": "2026-11-03T11:00:00+00:00",
        })
    )

    found = scan_sessions(str(tmp_path))

    assert sorted(Path(folder).name for folder in found["scanned"]) == [
        "archived",
        "plain",
        "subscribed",
    ]
    assert found["subscribed"] == [str(unified / "subscribed")]


@pytest.mark.asyncio
async def test_the_index_is_rebuilt_once_per_storage_root(tmp_path: Path) -> None:
    runs: list[str] = []

    class _Worker:
        def add_jobs(self, _job_set: str) -> None:
            pass

        async def run(self, job: str, args: dict[str, str]) -> dict[str, list[str]]:
            runs.append(job)
            return scan_sessions(args["storage_root"])

    rebuild = SubscriptionIndexRebuild(cast(Any, _Worker()))

    await rebuild.rebuild_once(str(tmp_path))
    await rebuild.rebuild_once(str(tmp_path))

    assert runs == ["subscriptions.scan"]


@pytest.mark.asyncio
async def test_waiting_for_a_turn_to_settle_does_not_hold_the_subscriptions(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY, KEY2)
    await adapter.read(KEY, "merged")
    adapter.settled = asyncio.Event()
    deciding = asyncio.create_task(adapter.read(KEY2, "merged"))
    await asyncio.sleep(0)

    await asyncio.wait_for(
        adapter.set_subscription(
            SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
        ),
        timeout=1,
    )
    adapter.settled.set()
    await deciding

    assert adapter.archived_after_merge == 1


@pytest.mark.asyncio
async def test_a_failed_announcement_does_not_stop_the_next_decision(
    tmp_path: Path,
) -> None:
    adapter = _ArchivingAdapter(tmp_path)
    await adapter.check(KEY)

    async def fail() -> None:
        raise OSError("index locked")

    publish = adapter._publish_to_index
    adapter._publish_to_index = fail
    with pytest.raises(OSError):
        await adapter.read(KEY, "merged")
    adapter._publish_to_index = publish
    await adapter.read(KEY, "merged")

    assert adapter.archived_after_merge == 1


def _auto_fix_events(
    telemetry_events: list[dict[str, Any]],
) -> list[tuple[str, dict[str, Any]]]:
    keys = (
        "session_id",
        "subscription_id",
        "event_kind",
        "verdict",
        "event_kinds",
        "nb_events",
        "pause_reason",
    )
    return [
        (
            event["event_name"].removeprefix("vibe.auto_fix."),
            {
                key: event["properties"][key]
                for key in keys
                if key in event["properties"]
            },
        )
        for event in telemetry_events
        if event["event_name"].startswith("vibe.auto_fix.")
    ]


@pytest.mark.asyncio
async def test_a_delivered_event_is_reported_detected_then_triggered_once(
    tmp_path: Path, on_branch: dict[str, bool], telemetry_events: list[dict[str, Any]]
) -> None:
    adapter = await _subscribed(tmp_path)
    subscription_id = _subscription_id(adapter)

    await adapter._evaluate_subscription(KEY, _snapshot(conflicting=True))
    await adapter._evaluate_subscription(KEY, _snapshot(conflicting=True))

    ids = {"session_id": "s1", "subscription_id": subscription_id}
    assert _auto_fix_events(telemetry_events) == [
        (
            "detected",
            ids | {"event_kind": "pull_request.check_failed", "verdict": "deliver"},
        ),
        (
            "detected",
            ids | {"event_kind": "pull_request.conflicting", "verdict": "deliver"},
        ),
        (
            "triggered",
            ids
            | {
                "event_kinds": [
                    "pull_request.check_failed",
                    "pull_request.conflicting",
                ],
                "nb_events": 2,
            },
        ),
    ]
    hashes = {
        event["properties"]["event_key_hash"]
        for event in telemetry_events
        if event["event_name"] == "vibe.auto_fix.detected"
    }
    assert len(hashes) == 2
    assert all(len(value) == 16 and "abc123" not in value for value in hashes)


@pytest.mark.asyncio
async def test_an_event_that_waits_for_a_busy_session_is_detected_once(
    tmp_path: Path, on_branch: dict[str, bool], telemetry_events: list[dict[str, Any]]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.fake_session.busy = True
    await adapter._evaluate_subscription(KEY, _snapshot())
    adapter.fake_session.busy = False

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert [name for name, _ in _auto_fix_events(telemetry_events)] == [
        "detected",
        "triggered",
    ]


@pytest.mark.asyncio
async def test_an_untrusted_comment_is_reported_as_skipped(
    tmp_path: Path, on_branch: dict[str, bool], telemetry_events: list[dict[str, Any]]
) -> None:
    adapter = await _subscribed(tmp_path)

    await adapter._evaluate_subscription(
        KEY, _snapshot(failing=(), comments=(_comment(7, "NONE"),))
    )

    assert _auto_fix_events(telemetry_events) == [
        (
            "detected",
            {
                "session_id": "s1",
                "subscription_id": _subscription_id(adapter),
                "event_kind": "pull_request.review_comment",
                "verdict": "skip_untrusted",
            },
        )
    ]


@pytest.mark.asyncio
async def test_leaving_the_pull_request_branch_is_reported_as_a_pause(
    tmp_path: Path, on_branch: dict[str, bool], telemetry_events: list[dict[str, Any]]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert _auto_fix_events(telemetry_events)[-2:] == [
        (
            "paused",
            {
                "session_id": "s1",
                "subscription_id": _subscription_id(adapter),
                "pause_reason": "checkout_mismatch",
            },
        ),
        (
            "triggered",
            {
                "session_id": "s1",
                "subscription_id": _subscription_id(adapter),
                "event_kinds": [CHECKOUT],
                "nb_events": 0,
            },
        ),
    ]


@pytest.mark.asyncio
async def test_a_spent_budget_is_reported_as_one_pause(
    tmp_path: Path, on_branch: dict[str, bool], telemetry_events: list[dict[str, Any]]
) -> None:
    adapter = await _subscribed(tmp_path)
    for head_sha in ("a1", "a2", "a3", "a4"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    await adapter._after_turn(completed=True)

    events = _auto_fix_events(telemetry_events)
    assert [name for name, _ in events].count("triggered") == 3
    assert [props for name, props in events if name == "paused"] == [
        {
            "session_id": "s1",
            "subscription_id": _subscription_id(adapter),
            "pause_reason": "stalled",
        }
    ]


@pytest.mark.asyncio
async def test_the_wake_turn_limit_is_reported_apart_from_a_stall(
    tmp_path: Path, on_branch: dict[str, bool], telemetry_events: list[dict[str, Any]]
) -> None:
    adapter = await _subscribed(tmp_path)
    for turn in range(MAX_WAKE_TURNS):
        adapter.fake_session.history.extend(_wake(f"w{turn}"))

    await adapter._after_turn(completed=True)

    events = _auto_fix_events(telemetry_events)
    assert [props["pause_reason"] for name, props in events if name == "paused"] == [
        "wake_limit"
    ]


@pytest.mark.asyncio
async def test_a_superseded_session_reports_its_pause_once(
    tmp_path: Path, on_branch: dict[str, bool], telemetry_events: list[dict[str, Any]]
) -> None:
    first = await _subscribed(tmp_path, "s1")
    await _subscribed(tmp_path, "s2")

    await first._evaluate_subscription(KEY, _snapshot(head_sha="a1"))
    await first._evaluate_subscription(KEY, _snapshot(head_sha="a2"))

    events = _auto_fix_events(telemetry_events)
    assert [name for name, _ in events] == ["paused"]
    paused = [props for name, props in events if name == "paused"]
    assert paused == [
        {
            "session_id": "s1",
            "subscription_id": _subscription_id(first),
            "pause_reason": "superseded",
        }
    ]


@pytest.mark.asyncio
async def test_a_corrupt_store_reports_no_pause(
    tmp_path: Path, telemetry_events: list[dict[str, Any]]
) -> None:
    adapter = _Adapter(tmp_path)
    store = adapter._session_dir() / "subscriptions.json"
    store.parent.mkdir(parents=True)
    store.write_text("not-json", encoding="utf-8")

    await adapter.restore_subscriptions()

    shown = adapter._subscriptions.find(KEY)
    assert shown is not None and shown.pause_reason == "store_corrupt"
    assert _auto_fix_events(telemetry_events) == []


@pytest.mark.asyncio
async def test_a_checkout_ask_that_finds_the_session_busy_reports_no_turn(
    tmp_path: Path, on_branch: dict[str, bool], telemetry_events: list[dict[str, Any]]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    adapter.fake_session.busy = True

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert [name for name, _ in _auto_fix_events(telemetry_events)] == [
        "detected",
        "paused",
    ]


@pytest.mark.asyncio
async def test_leaving_the_branch_while_the_turn_waits_is_reported_as_a_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    telemetry_events: list[dict[str, Any]],
) -> None:
    adapter = await _subscribed(tmp_path)
    answers = iter([True, False])
    monkeypatch.setattr(
        subscriptions_module,
        "_checkout_matches",
        lambda _cwd, _snapshot, _trust: next(answers, False),
    )

    await adapter._evaluate_subscription(KEY, _snapshot())

    events = _auto_fix_events(telemetry_events)
    assert [name for name, _ in events] == ["detected", "paused", "triggered"]
    assert events[1][1]["pause_reason"] == "checkout_mismatch"


@pytest.mark.asyncio
async def test_a_session_that_gets_its_pr_back_reports_each_takeover(
    tmp_path: Path, on_branch: dict[str, bool], telemetry_events: list[dict[str, Any]]
) -> None:
    first = await _subscribed(tmp_path, "s1")
    second = await _subscribed(tmp_path, "s2")

    await first._evaluate_subscription(KEY, _snapshot(head_sha="a1"))
    await first.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
    )
    await first._evaluate_subscription(KEY, _snapshot(head_sha="a2"))
    await second.set_subscription(
        SubscriptionsSetParams(session_id="s2", external_key=KEY, enabled=True)
    )
    await first._evaluate_subscription(KEY, _snapshot(head_sha="a3"))

    first_events = [
        (name, props.get("pause_reason"))
        for name, props in _auto_fix_events(telemetry_events)
        if props["session_id"] == "s1"
    ]
    assert first_events == [
        ("paused", "superseded"),
        ("detected", None),
        ("triggered", None),
        ("paused", "superseded"),
    ]


@pytest.mark.asyncio
async def test_a_second_takeover_is_reported_after_claiming_back_without_events(
    tmp_path: Path, on_branch: dict[str, bool], telemetry_events: list[dict[str, Any]]
) -> None:
    first = await _subscribed(tmp_path, "s1")
    second = await _subscribed(tmp_path, "s2")

    await first._evaluate_subscription(KEY, _snapshot(head_sha="a1"))
    await first.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
    )
    await second.set_subscription(
        SubscriptionsSetParams(session_id="s2", external_key=KEY, enabled=True)
    )
    await first._evaluate_subscription(KEY, _snapshot(head_sha="a2"))

    first_events = [
        (name, props.get("pause_reason"))
        for name, props in _auto_fix_events(telemetry_events)
        if props["session_id"] == "s1"
    ]
    assert first_events == [("paused", "superseded"), ("paused", "superseded")]


@pytest.mark.asyncio
async def test_an_untrusted_comment_after_getting_the_pr_back_is_reported(
    tmp_path: Path, on_branch: dict[str, bool], telemetry_events: list[dict[str, Any]]
) -> None:
    first = await _subscribed(tmp_path, "s1")
    await _subscribed(tmp_path, "s2")

    await first._evaluate_subscription(KEY, _snapshot(head_sha="a1"))
    await first.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
    )
    await first._evaluate_subscription(
        KEY, _snapshot(failing=(), comments=(_comment(7, "NONE"),))
    )

    first_events = [
        (name, props.get("verdict"))
        for name, props in _auto_fix_events(telemetry_events)
        if props["session_id"] == "s1"
    ]
    assert first_events == [("paused", None), ("detected", "skip_untrusted")]


LONG_AGO = "2026-11-01T09:00:00Z"


def _opened(
    adapter: _Adapter, how: Literal["created", "continued"] | None = "created"
) -> SimpleNamespace:
    opened = SimpleNamespace(
        external_key=KEY,
        external_url="https://github.com/o/r/pull/1",
        discovered_at="2026-12-08T12:01:00+00:00",
    )
    adapter._artifact_service = cast(
        Any,
        SimpleNamespace(
            watched=lambda: [(KEY, _details())],
            opened_by_session=lambda _key: how,
            list_artifacts=lambda: [opened],
        ),
    )
    return opened


@pytest.fixture
def in_worktree(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool | None]:
    checkout: dict[str, bool | None] = {"linked": True, "authored": True}
    monkeypatch.setattr(
        subscriptions_module,
        "_in_linked_worktree",
        lambda _cwd, _trust: checkout["linked"],
    )
    monkeypatch.setattr(
        subscriptions_module,
        "gh_account_authorship",
        lambda _url, _cwd: checkout["authored"],
    )
    return checkout


async def _with_defaults(
    tmp_path: Path,
    *,
    how: Literal["created", "continued"] | None = "created",
    auto_fix: bool = True,
    archive: bool = False,
    auto_merge: bool = False,
    session_id: str = "s1",
) -> _Adapter:
    adapter = _Adapter(tmp_path, session_id)
    adapter.auto_fix_default = auto_fix
    adapter.archive_default = archive
    adapter.auto_merge_default = auto_merge
    await adapter.mark_defaults_pending([cast(Any, _opened(adapter, how))])
    return adapter


def _read_of(
    snapshot: PullRequestSnapshot, *, head_repository_read: bool = True
) -> CachedPullRequest:
    return CachedPullRequest(
        external_key=KEY,
        snapshot=snapshot,
        read_at="T",
        full_read_at="T",
        head_repository_read=head_repository_read,
    )


async def _first_read(
    adapter: _Adapter,
    snapshot: PullRequestSnapshot | None = None,
    *,
    head_repository_read: bool = True,
) -> None:
    adapter.subscription_read(
        _read_of(snapshot or _snapshot(), head_repository_read=head_repository_read)
    )
    while adapter._subscription_tasks:
        await asyncio.gather(*adapter._subscription_tasks)


@pytest.mark.asyncio
async def test_a_pull_request_the_session_created_gets_auto_fix_by_default(
    tmp_path: Path, in_worktree: dict[str, bool | None], on_branch: dict[str, bool]
) -> None:
    adapter = await _with_defaults(tmp_path)
    [pending] = read_stored_subscriptions(adapter._session_dir() / "subscriptions.json")

    await _first_read(adapter)
    listed = await adapter.list_subscriptions(cast(Any, None))

    assert (pending.enabled, pending.default_pending) == (False, True)
    [shown] = listed.subscriptions
    assert (shown.enabled, shown.enabled_by, shown.archive_on_merge) == (
        True,
        "default",
        False,
    )
    assert await subscription_index().owners() == {KEY: "s1"}
    assert [call[0] for call in adapter.calls] == ["start"]


@pytest.mark.asyncio
async def test_the_archive_default_applies_on_its_own(
    tmp_path: Path, in_worktree: dict[str, bool | None]
) -> None:
    adapter = await _with_defaults(tmp_path, auto_fix=False, archive=True)

    await _first_read(adapter)
    [shown] = (await adapter.list_subscriptions(cast(Any, None))).subscriptions

    assert (
        shown.enabled,
        shown.archive_on_merge,
        shown.archive_on_merge_by_default,
    ) == (False, True, True)
    assert await subscription_index().owners() == {}


@pytest.mark.parametrize(
    ("how", "linked", "authored"),
    [
        pytest.param(None, True, True, id="checked-out-or-reopened"),
        pytest.param("created", False, True, id="main-checkout"),
        pytest.param("continued", True, False, id="someone-else-s-branch"),
        pytest.param("continued", True, None, id="branch-whose-author-gh-cannot-tell"),
        pytest.param("created", True, False, id="someone-else-s-recent-pr"),
    ],
)
@pytest.mark.asyncio
async def test_no_default_for_a_pull_request_the_session_did_not_open_in_its_worktree(
    tmp_path: Path,
    in_worktree: dict[str, bool | None],
    how: Literal["created", "continued"] | None,
    linked: bool,
    authored: bool | None,
) -> None:
    in_worktree.update(linked=linked, authored=authored)

    adapter = await _with_defaults(tmp_path, how=how, archive=True)

    assert adapter._subscriptions.snapshot() == []


@pytest.mark.parametrize(
    "created_at",
    [
        pytest.param(LONG_AGO, id="reopened-or-printed-by-a-failed-creation"),
        pytest.param(None, id="creation-time-unknown"),
    ],
)
@pytest.mark.asyncio
async def test_no_default_for_a_detected_pull_request_created_before_the_session_saw_it(
    tmp_path: Path, in_worktree: dict[str, bool | None], created_at: str | None
) -> None:
    adapter = await _with_defaults(tmp_path, archive=True)

    await _first_read(adapter, replace(_snapshot(), created_at=created_at))
    [stored] = adapter._subscriptions.snapshot()

    assert (stored.enabled, stored.archive_on_merge, stored.default_pending) == (
        False,
        None,
        False,
    )


@pytest.mark.asyncio
async def test_a_created_pull_request_keeps_the_default_when_gh_cannot_tell_its_author(
    tmp_path: Path, in_worktree: dict[str, bool | None]
) -> None:
    in_worktree["authored"] = None

    adapter = await _with_defaults(tmp_path)

    [pending] = adapter._subscriptions.snapshot()
    assert pending.default_pending is True


@pytest.mark.asyncio
async def test_a_branch_the_user_opened_and_continues_gets_the_default(
    tmp_path: Path, in_worktree: dict[str, bool | None]
) -> None:
    adapter = await _with_defaults(tmp_path, how="continued")

    await _first_read(adapter, replace(_snapshot(), created_at=LONG_AGO))

    assert adapter._subscriptions.find(KEY) is not None
    assert await subscription_index().owners() == {KEY: "s1"}


@pytest.mark.asyncio
async def test_no_pending_default_while_both_defaults_are_off(
    tmp_path: Path, in_worktree: dict[str, bool | None]
) -> None:
    adapter = await _with_defaults(tmp_path, auto_fix=False)

    assert adapter._subscriptions.snapshot() == []


@pytest.mark.parametrize("held", ["live", "archived"])
@pytest.mark.asyncio
async def test_the_default_never_takes_a_pull_request_another_session_holds(
    tmp_path: Path, in_worktree: dict[str, bool | None], held: str
) -> None:
    index = subscription_index()
    await index.claim("s2", KEY)
    if held == "archived":
        await index.archive("s2")
    adapter = await _with_defaults(tmp_path, archive=True)

    await _first_read(adapter)
    [stored] = adapter._subscriptions.snapshot()
    [shown] = (await adapter.list_subscriptions(cast(Any, None))).subscriptions

    assert (stored.enabled, stored.default_pending, stored.archive_on_merge) == (
        False,
        False,
        None,
    )
    assert (shown.enabled, shown.pause_reason) == (False, None)
    assert await index.holder(KEY) == "s2"


@pytest.mark.asyncio
async def test_a_pull_request_claimed_while_the_default_applies_gets_no_archive_either(
    tmp_path: Path, in_worktree: dict[str, bool | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    index = subscription_index()
    adapter = await _with_defaults(tmp_path, archive=True)
    read_holder = SubscriptionIndex.holder

    async def claimed_right_after(
        self: SubscriptionIndex, external_key: str
    ) -> str | None:
        holder = await read_holder(self, external_key)
        await self.claim("s2", external_key)
        return holder

    monkeypatch.setattr(SubscriptionIndex, "holder", claimed_right_after)

    await _first_read(adapter)
    [stored] = adapter._subscriptions.snapshot()

    assert (stored.enabled, stored.archive_on_merge, stored.default_pending) == (
        False,
        None,
        False,
    )
    assert await index.owners() == {KEY: "s2"}


@pytest.mark.asyncio
async def test_auto_fix_on_by_default_is_announced_when_the_archive_default_fails(
    tmp_path: Path, in_worktree: dict[str, bool | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = await _with_defaults(tmp_path, archive=True)

    async def full_disk(*_args: object, **_kwargs: object) -> None:
        raise SubscriptionStoreError("disk full")

    monkeypatch.setattr(subscriptions_module, "apply_archive_on_merge", full_disk)

    await _first_read(adapter)
    [stored] = adapter._subscriptions.snapshot()
    [(_method, update)] = cast(Any, adapter._services).notified[-1:]

    assert (stored.enabled, stored.default_pending) == (True, False)
    assert [item.enabled for item in update.subscriptions] == [True]
    assert await subscription_index().default_settled(KEY)


@pytest.mark.parametrize("held", ["live", "archived"])
@pytest.mark.asyncio
async def test_a_default_from_before_the_first_save_yields_to_a_session_that_claimed_since(
    tmp_path: Path,
    in_worktree: dict[str, bool | None],
    monkeypatch: pytest.MonkeyPatch,
    held: str,
) -> None:
    adapter = await _with_defaults(tmp_path, archive=True)
    saved = False
    monkeypatch.setattr(adapter, "_persists_to_disk", lambda: saved)
    await _first_read(adapter)
    index = subscription_index()
    await index.claim("s2", KEY)
    if held == "archived":
        await index.archive("s2")

    saved = True
    await adapter.persist_subscriptions_after_promotion(was_ephemeral=True)
    [stored] = adapter._subscriptions.snapshot()

    assert (stored.enabled, stored.archive_on_merge) == (False, None)
    assert await index.holder(KEY) == "s2"


@pytest.mark.parametrize(
    "snapshot",
    [
        pytest.param(replace(_snapshot(), state="merged"), id="merged"),
        pytest.param(replace(_snapshot(), source_repository="fork/r"), id="fork"),
        pytest.param(replace(_snapshot(), source_repository=None), id="deleted-fork"),
    ],
)
@pytest.mark.asyncio
async def test_no_default_for_a_settled_or_fork_pull_request(
    tmp_path: Path, in_worktree: dict[str, bool | None], snapshot: PullRequestSnapshot
) -> None:
    adapter = await _with_defaults(tmp_path, archive=True)

    await _first_read(adapter, snapshot)
    [stored] = adapter._subscriptions.snapshot()

    assert (stored.enabled, stored.archive_on_merge, stored.default_pending) == (
        False,
        None,
        False,
    )


@pytest.mark.asyncio
async def test_the_default_applies_once_and_the_switch_decides_after(
    tmp_path: Path, in_worktree: dict[str, bool | None]
) -> None:
    adapter = await _with_defaults(tmp_path, archive=True)
    await _first_read(adapter)

    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=False)
    )
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, archive_on_merge=True)
    )
    await _first_read(adapter)
    [shown] = (await adapter.list_subscriptions(cast(Any, None))).subscriptions

    assert (shown.enabled, shown.enabled_by) == (False, "user")
    assert (shown.archive_on_merge, shown.archive_on_merge_by_default) == (True, False)


@pytest.mark.asyncio
async def test_a_switch_flipped_before_the_first_read_wins_over_the_default(
    tmp_path: Path, in_worktree: dict[str, bool | None]
) -> None:
    adapter = await _with_defaults(tmp_path)
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, archive_on_merge=True)
    )

    await _first_read(adapter)
    [stored] = adapter._subscriptions.snapshot()

    assert (stored.enabled, stored.default_pending) == (False, False)


@pytest.mark.asyncio
async def test_the_auto_merge_default_turns_auto_merge_on_at_github(
    tmp_path: Path, in_worktree: dict[str, bool | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _github_auto_merge(monkeypatch, _GitHubAutoMerge())
    adapter = await _with_defaults(tmp_path, auto_fix=False, auto_merge=True)

    await _first_read(adapter)

    assert github.calls == [(KEY, True)]
    [stored] = adapter._subscriptions.snapshot()
    assert (stored.default_pending, stored.auto_merge_default_pending) == (False, False)
    await _first_read(adapter)
    assert github.calls == [(KEY, True)]


@pytest.mark.asyncio
async def test_the_auto_merge_default_calls_github_without_holding_the_subscriptions(
    tmp_path: Path, in_worktree: dict[str, bool | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _github_auto_merge(monkeypatch, _GitHubAutoMerge())
    adapter = await _with_defaults(tmp_path, auto_fix=False, auto_merge=True)
    github.watched_lock = adapter._subscriptions_lock

    await _first_read(adapter)
    [stored] = adapter._subscriptions.snapshot()

    assert github.locked_during_calls == [False]
    assert stored.auto_merge_default_pending is False


@pytest.mark.asyncio
async def test_a_read_while_github_answers_does_not_ask_github_again(
    tmp_path: Path, in_worktree: dict[str, bool | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _github_auto_merge(monkeypatch, _GitHubAutoMerge())
    github.answers = asyncio.Event()
    adapter = await _with_defaults(tmp_path, auto_fix=False, auto_merge=True)

    adapter.subscription_read(_read_of(_snapshot()))
    while not github.calls:
        await asyncio.sleep(0)
    adapter.subscription_read(_read_of(_snapshot()))
    for _ in range(50):
        await asyncio.sleep(0)
    github.answers.set()
    while adapter._subscription_tasks:
        await asyncio.gather(*adapter._subscription_tasks)
    [stored] = adapter._subscriptions.snapshot()

    assert github.calls == [(KEY, True)]
    assert stored.auto_merge_default_pending is False


@pytest.mark.asyncio
async def test_the_auto_merge_default_stays_pending_while_github_answers(
    tmp_path: Path, in_worktree: dict[str, bool | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _github_auto_merge(monkeypatch, _GitHubAutoMerge())
    github.answers = asyncio.Event()
    adapter = await _with_defaults(tmp_path, auto_fix=False, auto_merge=True)

    adapter.subscription_read(_read_of(_snapshot()))
    while not github.calls:
        await asyncio.sleep(0)
    [stored] = read_stored_subscriptions(adapter._session_dir() / "subscriptions.json")
    await adapter.stop_subscriptions()
    github.answers.set()
    restarted = _Adapter(tmp_path, "s1")
    restarted.auto_merge_default = True
    _opened(restarted)
    await restarted._subscriptions.restore()
    await _first_read(restarted)

    assert stored.auto_merge_default_pending is True
    assert github.calls == [(KEY, True), (KEY, True)]
    [settled] = restarted._subscriptions.snapshot()
    assert settled.auto_merge_default_pending is False


@pytest.mark.asyncio
async def test_the_auto_merge_default_waits_for_a_draft_to_be_ready(
    tmp_path: Path, in_worktree: dict[str, bool | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _github_auto_merge(monkeypatch, _GitHubAutoMerge())
    adapter = await _with_defaults(tmp_path, auto_fix=False, auto_merge=True)
    draft = replace(_snapshot(), state="draft")

    await _first_read(adapter, draft)
    [stored] = adapter._subscriptions.snapshot()

    assert github.calls == []
    assert (stored.default_pending, stored.auto_merge_default_pending) == (False, True)

    await _first_read(adapter)
    [stored] = adapter._subscriptions.snapshot()

    assert github.calls == [(KEY, True)]
    assert stored.auto_merge_default_pending is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "state"),
    [
        pytest.param("refused", "open", id="github-refuses"),
        pytest.param("closed", "closed", id="closed-before-ready"),
        pytest.param("already-on", "open", id="already-on-at-github"),
    ],
)
async def test_the_auto_merge_default_is_spent_when_github_does_not_turn_it_on(
    tmp_path: Path,
    in_worktree: dict[str, bool | None],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    state: str,
) -> None:
    github = _github_auto_merge(
        monkeypatch,
        _GitHubAutoMerge(refuses="Auto merge is not allowed for this repository"),
    )
    adapter = await _with_defaults(tmp_path, auto_fix=False, auto_merge=True)
    snapshot = replace(
        _snapshot(),
        state=state,
        is_auto_merge_enabled=True if outcome == "already-on" else None,
    )

    await _first_read(adapter, snapshot)
    [stored] = adapter._subscriptions.snapshot()

    assert github.calls == ([(KEY, True)] if outcome == "refused" else [])
    assert stored.auto_merge_default_pending is False


@pytest.mark.asyncio
@pytest.mark.parametrize("settled_elsewhere", [False, True])
async def test_no_auto_merge_default_for_a_pull_request_the_other_defaults_skip(
    tmp_path: Path,
    in_worktree: dict[str, bool | None],
    monkeypatch: pytest.MonkeyPatch,
    settled_elsewhere: bool,
) -> None:
    github = _github_auto_merge(monkeypatch, _GitHubAutoMerge())
    adapter = await _with_defaults(tmp_path, auto_fix=False, auto_merge=True)
    snapshot = _snapshot()
    if settled_elsewhere:
        await subscription_index().settle_default(KEY)
    else:
        snapshot = replace(snapshot, created_at=LONG_AGO)

    await _first_read(adapter, snapshot)
    [stored] = adapter._subscriptions.snapshot()

    assert github.calls == []
    assert (stored.default_pending, stored.auto_merge_default_pending) == (False, False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "calls"),
    [
        pytest.param("eligible", [(KEY, True)], id="keeps-the-default"),
        pytest.param("older", [], id="created-before-the-session-saw-it"),
        pytest.param("settled-elsewhere", [], id="defaults-used-by-another-session"),
    ],
)
async def test_a_switch_flipped_before_the_first_read_keeps_the_auto_merge_checks(
    tmp_path: Path,
    in_worktree: dict[str, bool | None],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    calls: list[tuple[str, bool]],
) -> None:
    github = _github_auto_merge(monkeypatch, _GitHubAutoMerge())
    adapter = await _with_defaults(tmp_path, auto_fix=False, auto_merge=True)
    if case == "settled-elsewhere":
        await subscription_index().settle_default(KEY)
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, archive_on_merge=True)
    )
    snapshot = _snapshot()
    if case == "older":
        snapshot = replace(snapshot, created_at=LONG_AGO)

    await _first_read(adapter, snapshot)
    [stored] = adapter._subscriptions.snapshot()

    assert github.calls == calls
    assert stored.auto_merge_default_pending is False


@pytest.mark.asyncio
@pytest.mark.parametrize("read_first", [False, True])
async def test_a_cleared_session_keeps_the_auto_merge_default_only_once_it_was_checked(
    tmp_path: Path,
    in_worktree: dict[str, bool | None],
    monkeypatch: pytest.MonkeyPatch,
    read_first: bool,
) -> None:
    github = _github_auto_merge(monkeypatch, _GitHubAutoMerge())
    source = await _with_defaults(tmp_path, auto_fix=False, auto_merge=True)
    if read_first:
        await _first_read(source, replace(_snapshot(), state="draft"))
    replacement = _Adapter(tmp_path, "cleared")
    replacement.auto_merge_default = True
    _opened(replacement)

    await replacement.carry_subscriptions_from("s1")
    [carried] = replacement._subscriptions.snapshot()

    assert carried.auto_merge_default_pending is read_first
    await _first_read(replacement, replace(_snapshot(), created_at=LONG_AGO))
    assert github.calls == []


@pytest.mark.asyncio
async def test_a_waiting_draft_loses_the_auto_merge_default_once_it_is_turned_off(
    tmp_path: Path, in_worktree: dict[str, bool | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _github_auto_merge(monkeypatch, _GitHubAutoMerge())
    adapter = await _with_defaults(tmp_path, auto_fix=False, auto_merge=True)
    await _first_read(adapter, replace(_snapshot(), state="draft"))

    adapter.auto_merge_default = False
    await _first_read(adapter)
    [stored] = adapter._subscriptions.snapshot()

    assert github.calls == []
    assert stored.auto_merge_default_pending is False


@pytest.mark.asyncio
async def test_the_auto_merge_default_is_retried_after_a_failed_request(
    tmp_path: Path, in_worktree: dict[str, bool | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _github_auto_merge(
        monkeypatch, _GitHubAutoMerge(refuses="GitHub rate limit", transient=True)
    )
    adapter = await _with_defaults(tmp_path, auto_fix=False, auto_merge=True)

    await _first_read(adapter)
    [waiting] = adapter._subscriptions.snapshot()
    github.refuses = ""
    await _first_read(adapter)
    [stored] = adapter._subscriptions.snapshot()

    assert waiting.auto_merge_default_pending is True
    assert github.calls == [(KEY, True), (KEY, True)]
    assert stored.auto_merge_default_pending is False


@pytest.mark.asyncio
async def test_a_fork_does_not_inherit_a_waiting_auto_merge_default(
    tmp_path: Path, in_worktree: dict[str, bool | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _github_auto_merge(monkeypatch, _GitHubAutoMerge())
    parent = await _with_defaults(tmp_path, auto_fix=False, auto_merge=True)
    await _first_read(parent, replace(_snapshot(), state="draft"))
    fork = _Adapter(tmp_path, "fork")
    fork.auto_merge_default = True
    _opened(fork)

    await fork.copy_subscriptions_from_fork("s1")
    await _first_read(fork)
    [copied] = fork._subscriptions.snapshot()

    assert copied.auto_merge_default_pending is False
    assert github.calls == []


@pytest.mark.asyncio
async def test_a_pending_default_survives_a_restart(
    tmp_path: Path, in_worktree: dict[str, bool | None]
) -> None:
    await _with_defaults(tmp_path)
    restarted = _Adapter(tmp_path, "s1")
    restarted.auto_fix_default = True
    await restarted.restore_subscriptions()

    await _first_read(restarted)
    [shown] = (await restarted.list_subscriptions(cast(Any, None))).subscriptions

    assert (shown.enabled, shown.enabled_by) == (True, "default")


@pytest.mark.asyncio
async def test_a_read_where_auto_fix_is_not_offered_keeps_the_default_pending(
    tmp_path: Path, in_worktree: dict[str, bool | None]
) -> None:
    adapter = await _with_defaults(tmp_path)
    adapter.desktop = False

    await _first_read(adapter)
    [stored] = adapter._subscriptions.snapshot()
    adapter.desktop = True
    await _first_read(adapter)
    [shown] = (await adapter.list_subscriptions(cast(Any, None))).subscriptions

    assert (stored.enabled, stored.default_pending) == (False, True)
    assert (shown.enabled, shown.enabled_by) == (True, "default")


class _GitHubAutoMerge:
    def __init__(
        self,
        *,
        reads_back: bool | None = None,
        refuses: str = "",
        transient: bool = False,
    ) -> None:
        self.reads_back = reads_back
        self.refuses = refuses
        self.transient = transient
        self.calls: list[tuple[str, bool]] = []
        self.watched_lock: asyncio.Lock | None = None
        self.locked_during_calls: list[bool] = []
        self.answers: asyncio.Event | None = None

    async def __call__(self, artifact: Any, *, enabled: bool) -> Any:
        self.calls.append((artifact.external_key, enabled))
        if self.watched_lock is not None:
            self.locked_during_calls.append(self.watched_lock.locked())
        if self.answers is not None:
            await self.answers.wait()
        if self.refuses:
            raise AutoMergeError(self.refuses, refused=not self.transient)
        read = enabled if self.reads_back is None else self.reads_back
        return SimpleNamespace(details=SimpleNamespace(is_auto_merge_enabled=read))


def _github_auto_merge(
    monkeypatch: pytest.MonkeyPatch, github: _GitHubAutoMerge
) -> _GitHubAutoMerge:
    monkeypatch.setattr(subscriptions_module, "set_auto_merge", github)
    return github


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_the_agent_attaches_a_pull_request_and_sets_its_auto_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    github = _github_auto_merge(monkeypatch, _GitHubAutoMerge())
    adapter = _attaching(tmp_path, held=False)

    result = await adapter.set_pr_auto_merge(
        SetPrAutoMergeArgs(pull_request="#1", enabled=enabled)
    )

    assert github.calls == [(KEY, enabled)]
    assert (result.pull_request, result.enabled, result.attached) == (
        KEY,
        enabled,
        True,
    )
    assert adapter.announced == [KEY]
    assert adapter.watches == 1
    assert result.message.startswith(f"Auto-merge is {'on' if enabled else 'off'}")
    assert await subscription_index().owners() == {}


@pytest.mark.asyncio
async def test_the_agent_hears_github_s_reason_for_refusing_auto_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _github_auto_merge(
        monkeypatch,
        _GitHubAutoMerge(refuses="Auto merge is not allowed for this repository"),
    )
    adapter = _attaching(tmp_path, held=True)

    with pytest.raises(PullRequestToolError) as refused:
        await adapter.set_pr_auto_merge(SetPrAutoMergeArgs(pull_request="1"))

    assert str(refused.value) == (
        f"GitHub did not turn auto-merge on for https://{KEY}: Auto merge is not "
        "allowed for this repository"
    )


@pytest.mark.asyncio
async def test_auto_merge_reports_the_state_github_reads_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _github_auto_merge(monkeypatch, _GitHubAutoMerge(reads_back=False))
    adapter = _attaching(tmp_path, held=True)

    result = await adapter.set_pr_auto_merge(SetPrAutoMergeArgs(pull_request="1"))

    assert result.enabled is False
    assert (
        result.message
        == f"GitHub reports auto-merge off for https://{KEY}: tell the user."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("desktop", "pull_request", "error"),
    [
        pytest.param(False, "1", "not available here", id="not-desktop"),
        pytest.param(
            True,
            "https://github.example.com/o/r/pull/1",
            "Only github.com pull requests are supported",
            id="ghe",
        ),
    ],
)
async def test_the_agent_cannot_set_auto_merge_where_it_cannot_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    desktop: bool,
    pull_request: str,
    error: str,
) -> None:
    github = _github_auto_merge(monkeypatch, _GitHubAutoMerge())
    adapter = _attaching(tmp_path, held=False)
    adapter.desktop = desktop

    with pytest.raises(PullRequestToolError, match=error):
        await adapter.set_pr_auto_merge(SetPrAutoMergeArgs(pull_request=pull_request))

    assert cast(_Attachable, adapter._artifact_service).asked == []
    assert adapter.announced == []
    assert github.calls == []


@pytest.mark.parametrize(
    "undecided", ["unreadable-checkout", "head-not-read", "failed-save"]
)
@pytest.mark.asyncio
async def test_a_read_that_cannot_decide_keeps_the_default_pending(
    tmp_path: Path,
    in_worktree: dict[str, bool | None],
    monkeypatch: pytest.MonkeyPatch,
    undecided: str,
) -> None:
    adapter = await _with_defaults(tmp_path)
    snapshot = _snapshot()
    if undecided == "unreadable-checkout":
        adapter.checkout_unreadable = True
    if undecided == "failed-save":
        real = subscriptions_module.apply_default_enabled

        async def fails_once(*args: Any, **kwargs: Any) -> bool:
            monkeypatch.setattr(subscriptions_module, "apply_default_enabled", real)
            raise SubscriptionStoreError("disk full")

        monkeypatch.setattr(subscriptions_module, "apply_default_enabled", fails_once)

    await _first_read(
        adapter,
        replace(snapshot, source_repository=None)
        if undecided == "head-not-read"
        else snapshot,
        head_repository_read=undecided != "head-not-read",
    )
    [stored] = adapter._subscriptions.snapshot()
    adapter.checkout_unreadable = False
    await _first_read(adapter, snapshot)
    [shown] = (await adapter.list_subscriptions(cast(Any, None))).subscriptions

    assert (stored.enabled, stored.default_pending) == (False, True)
    assert (shown.enabled, shown.enabled_by) == (True, "default")


@pytest.mark.asyncio
async def test_a_pull_request_turned_off_stays_off_in_a_session_that_continues_it(
    tmp_path: Path, in_worktree: dict[str, bool | None]
) -> None:
    first = await _with_defaults(tmp_path)
    await _first_read(first)
    await first.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=False)
    )

    later = await _with_defaults(tmp_path, how="continued", session_id="s2")
    await _first_read(later)
    [stored] = later._subscriptions.snapshot()

    assert (stored.enabled, stored.default_pending) == (False, False)
    assert await subscription_index().holder(KEY) is None


@pytest.mark.asyncio
async def test_a_switch_flipped_before_the_first_read_holds_in_a_later_session(
    tmp_path: Path, in_worktree: dict[str, bool | None]
) -> None:
    first = await _with_defaults(tmp_path, archive=True)
    await first.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, archive_on_merge=True)
    )

    later = await _with_defaults(
        tmp_path, how="continued", archive=True, session_id="s2"
    )
    await _first_read(later)
    [stored] = later._subscriptions.snapshot()

    assert await subscription_index().default_settled(KEY)
    assert (stored.enabled, stored.archive_on_merge, stored.default_pending) == (
        False,
        None,
        False,
    )


def _checks(**statuses: str) -> ChecksSummary:
    return ChecksSummary(
        state="fail",
        checked_at="T",
        checks=[
            CheckStatus(name=name, status=cast(Any, status), url="")
            for name, status in statuses.items()
        ],
    )


def _review(review_id: int, state: str) -> Review:
    return Review(
        id=review_id,
        body="Please rename this.",
        url=f"https://github.com/o/r/pull/1#pullrequestreview-{review_id}",
        author_login="someone",
        author_type="User",
        author_association="MEMBER",
        state=state,
    )


def _thread(*comments: ReviewComment, resolved: bool = False) -> PullRequestActivity:
    return PullRequestActivity(
        head_sha="abc123", threads=(ReviewThread(resolved=resolved, comments=comments),)
    )


def _stalled_wakes(adapter: _Adapter, key: str = KEY) -> int:
    subscription = adapter._subscriptions.find(key)
    assert subscription is not None
    return subscription.stalled_wakes


def _paused(adapter: _Adapter, key: str = KEY) -> tuple[str, str | None]:
    subscription = adapter._subscriptions.find(key)
    assert subscription is not None
    return subscription.state, subscription.pause_reason


@pytest.mark.asyncio
async def test_wake_ups_that_each_solve_a_problem_are_never_spent(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    snapshots = [
        _snapshot(head_sha="a1"),
        replace(
            _snapshot(head_sha="a2", failing=()),
            checks=_checks(lint="pass", test="fail"),
        ),
        replace(_snapshot(head_sha="a3", failing=()), merge_status="conflicting"),
        replace(
            _snapshot(head_sha="a4", failing=()),
            activity=_thread(_comment(7, "MEMBER")),
        ),
        replace(
            _snapshot(head_sha="a5", failing=()),
            activity=_thread(_comment(9, "MEMBER")),
        ),
    ]

    for snapshot in snapshots:
        await adapter._evaluate_subscription(KEY, snapshot)

    assert _kinds(adapter) == [
        "pull_request.check_failed",
        "pull_request.check_failed",
        "pull_request.conflicting",
        "pull_request.review_comment",
        "pull_request.review_comment",
    ]
    assert _stalled_wakes(adapter) == 0


@pytest.mark.asyncio
async def test_a_wake_up_that_solves_one_of_its_problems_is_not_a_stall(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    both = _snapshot(failing=("lint", "test"))

    await adapter._evaluate_subscription(
        KEY, replace(both, activity=PullRequestActivity(head_sha="a1"))
    )
    await adapter._evaluate_subscription(
        KEY, replace(_snapshot(head_sha="a2"), checks=_checks(lint="pass", test="fail"))
    )

    assert _stalled_wakes(adapter) == 0


@pytest.mark.asyncio
async def test_a_check_still_running_decides_nothing(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    snapshots = [
        _snapshot(head_sha="a1"),
        _snapshot(head_sha="a2"),
        _snapshot(head_sha="a3"),
        replace(_snapshot(head_sha="a4"), checks=_checks(lint="pending", test="fail")),
    ]

    for snapshot in snapshots:
        await adapter._evaluate_subscription(KEY, snapshot)
    stalled = _stalled_wakes(adapter)

    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a5"))

    assert (stalled, _stalled_wakes(adapter)) == (2, 2)
    assert len(adapter.calls) == 5


@pytest.mark.asyncio
async def test_a_review_comment_counts_as_solved_once_the_author_answers(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    reply = replace(_comment(8, "MEMBER"), author_login="pierre")
    asked = (_comment(7, "MEMBER"), _comment(9, "MEMBER"))
    snapshots = [
        _thread(asked[0]),
        _thread(*asked),
        _thread(*asked, reply, _comment(11, "MEMBER")),
        _thread(*asked, reply, _comment(11, "MEMBER"), _comment(13, "MEMBER")),
    ]
    stalls = []
    for head_sha, activity in zip(("a1", "a2", "a3", "a4"), snapshots, strict=True):
        await adapter._evaluate_subscription(
            KEY, replace(_snapshot(head_sha=head_sha, failing=()), activity=activity)
        )
        stalls.append(_stalled_wakes(adapter))

    assert [call[0] for call in adapter.calls] == ["start"] * 4
    assert stalls == [0, 1, 0, 1]


@pytest.mark.asyncio
async def test_the_user_writing_starts_the_count_over(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    for head_sha in ("a1", "a2", "a3"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    adapter.fake_session.user_turn("user")
    await adapter._after_turn(completed=True)

    for head_sha in ("a4", "a5", "a6"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    delivered = len(adapter.calls)
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a7"))

    assert delivered == 6
    assert [call[0] for call in adapter.calls] == ["start"] * 6
    assert _paused(adapter) == ("paused", "budget_exhausted")


@pytest.mark.asyncio
async def test_a_wake_up_counts_once_however_many_reads_find_the_session_busy(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a1"))
    adapter.fake_session.busy = True
    for head_sha in ("a2", "a3", "a4"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    adapter.fake_session.busy = False

    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a5"))

    assert _stalled_wakes(adapter) == 1
    assert _paused(adapter) == ("active", None)


@pytest.mark.asyncio
async def test_what_a_wake_up_handled_outlasts_the_ledger_pruning_before_the_next(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a1"))
    # An untrusted comment on the next head prunes the keys of the old one.
    untrusted = replace(
        _snapshot(head_sha="a2", failing=()),
        checks=_checks(lint="pass"),
        activity=PullRequestActivity(
            head_sha="a2",
            threads=(ReviewThread(resolved=False, comments=(_comment(5, "NONE"),)),),
        ),
    )
    await adapter._evaluate_subscription(KEY, untrusted)
    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    kept = set(subscription.ledger)

    await adapter._evaluate_subscription(
        KEY, replace(_snapshot(head_sha="a3"), checks=_checks(lint="pass", test="fail"))
    )

    assert "check_failed:a1:lint" in kept
    assert _stalled_wakes(adapter) == 0


@pytest.mark.asyncio
async def test_wake_ups_that_keep_solving_something_still_pause_at_the_limit(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    flaky = [_checks(lint="fail", test="pass"), _checks(lint="pass", test="fail")]

    for turn in range(MAX_WAKE_TURNS + 1):
        await adapter._evaluate_subscription(
            KEY,
            replace(_snapshot(head_sha=f"a{turn}", failing=()), checks=flaky[turn % 2]),
        )

    assert len(adapter.calls) == MAX_WAKE_TURNS
    assert _stalled_wakes(adapter) == 0
    assert _paused(adapter) == ("paused", "budget_exhausted")


@pytest.mark.asyncio
async def test_a_stalled_pull_request_does_not_pause_the_others(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter._artifact_service = cast(
        Any, SimpleNamespace(watched=lambda: [(KEY, _details()), (KEY2, _details(2))])
    )
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY2, enabled=True)
    )
    adapter.calls.clear()
    for head_sha in ("a1", "a2", "a3", "a4"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))

    await adapter._evaluate_subscription(KEY2, _snapshot(head_sha="b1"))

    assert len(adapter.calls) == 4
    assert _paused(adapter, KEY2) == ("active", None)


@pytest.mark.asyncio
async def test_stalls_before_the_user_wrote_do_not_count_after_another_pr_wakes(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter._artifact_service = cast(
        Any, SimpleNamespace(watched=lambda: [(KEY, _details()), (KEY2, _details(2))])
    )
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY2, enabled=True)
    )
    for head_sha in ("a1", "a2", "a3", "a4"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    paused = _paused(adapter)
    adapter.fake_session.user_turn("user")
    await adapter._after_turn(completed=True)
    await adapter._evaluate_subscription(KEY2, _snapshot(head_sha="b1"))
    await adapter._after_turn(completed=True)

    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a5"))

    assert paused == ("paused", "budget_exhausted")
    assert (_paused(adapter), _stalled_wakes(adapter)) == (("active", None), 1)


@pytest.mark.asyncio
async def test_a_user_message_written_while_a_wake_up_waits_clears_its_stalls(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    for head_sha in ("a1", "a2"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))

    async def user_writes() -> None:
        adapter.fake_session.user_turn("user")

    adapter.prepare = user_writes

    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a3"))

    assert (_paused(adapter), _stalled_wakes(adapter)) == (("active", None), 0)


@pytest.mark.asyncio
async def test_a_read_while_a_turn_runs_does_not_judge_that_turn(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    for head_sha in ("a1", "a2", "a3"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    adapter.fake_session.busy = True
    adapter.fake_session.active_turn_id = "wake-3"

    await adapter._evaluate_subscription(
        KEY, _snapshot(head_sha="a3", failing=("lint", "test"))
    )

    assert (_paused(adapter), _stalled_wakes(adapter)) == (("active", None), 2)


@pytest.mark.asyncio
async def test_a_read_from_the_turn_replayed_once_it_ends_does_not_judge_that_turn(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = await _subscribed(tmp_path)
    for head_sha in ("a1", "a2", "a3"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    read_during_the_turn = CachedPullRequest(
        external_key=KEY,
        snapshot=_snapshot(head_sha="a3", failing=("lint", "test")),
        read_at="T",
        full_read_at="T",
    )
    adapter.fake_session.busy = True
    adapter.fake_session.active_turn_id = "wake-3"
    await adapter._evaluate_subscription(KEY, read_during_the_turn.snapshot)
    adapter.fake_session.busy = False
    adapter.fake_session.active_turn_id = None
    adapter.calls.clear()
    monkeypatch.setattr(
        subscriptions_module,
        "pull_request_cache",
        lambda: SimpleNamespace(
            get=lambda _key: read_during_the_turn, set_subscribed=lambda _keys: None
        ),
    )

    await adapter._after_turn(completed=True)
    await asyncio.gather(*adapter._subscription_tasks)

    assert (_paused(adapter), _stalled_wakes(adapter)) == (("active", None), 2)
    assert len(adapter.calls) == 1


@pytest.mark.asyncio
async def test_a_cached_read_evaluated_outside_a_turn_end_judges_the_last_wake_up(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = await _subscribed(tmp_path)
    for head_sha in ("a1", "a2", "a3"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    cached = CachedPullRequest(
        external_key=KEY,
        snapshot=_snapshot(head_sha="a4"),
        read_at="T",
        full_read_at="T",
    )
    monkeypatch.setattr(
        subscriptions_module,
        "pull_request_cache",
        lambda: SimpleNamespace(get=lambda _key: cached),
    )

    adapter.evaluate_cached_subscriptions()
    await asyncio.gather(*adapter._subscription_tasks)

    assert (_paused(adapter), _stalled_wakes(adapter)) == (
        ("paused", "budget_exhausted"),
        3,
    )


@pytest.mark.asyncio
async def test_turning_auto_fix_on_again_starts_the_count_over(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    for head_sha in ("a1", "a2", "a3", "a4"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    paused = _paused(adapter)

    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
    )

    assert paused == ("paused", "budget_exhausted")
    assert (_paused(adapter), _stalled_wakes(adapter)) == (("active", None), 0)


@pytest.mark.parametrize(
    ("handled", "snapshot", "expected"),
    [
        pytest.param([], _snapshot(), None, id="nothing-handled"),
        pytest.param(["check_failed:old:lint"], _snapshot(), False, id="still-failing"),
        pytest.param(
            ["check_failed:old:lint"],
            replace(_snapshot(), checks=None),
            None,
            id="checks-unread",
        ),
        pytest.param(
            ["check_failed:old:lint"],
            _snapshot(failing=("test",)),
            None,
            id="not-reported-yet",
        ),
        pytest.param(
            ["conflicting:old"],
            _snapshot(conflicting=True),
            False,
            id="still-conflicting",
        ),
        pytest.param(["conflicting:old"], _snapshot(), True, id="conflict-lifted"),
        pytest.param(
            ["conflicting:old"],
            replace(_snapshot(), merge_status=None),
            None,
            id="merge-status-unknown",
        ),
        pytest.param(["review:5"], _snapshot(), None, id="review-out-of-reach"),
        pytest.param(
            ["review_comment:5"], _snapshot(), None, id="comment-out-of-reach"
        ),
        pytest.param(
            ["review:5"],
            replace(
                _snapshot(),
                activity=PullRequestActivity(
                    head_sha="abc123", reviews=(_review(5, "DISMISSED"),)
                ),
            ),
            True,
            id="review-no-longer-asks-for-changes",
        ),
        pytest.param(
            ["review:5"],
            replace(
                _snapshot(),
                activity=PullRequestActivity(
                    head_sha="abc123",
                    reviews=(_review(5, "CHANGES_REQUESTED"), _review(6, "APPROVED")),
                ),
            ),
            True,
            id="review-superseded-by-its-author",
        ),
        pytest.param(
            ["review:5"],
            replace(
                _snapshot(),
                activity=PullRequestActivity(
                    head_sha="abc123",
                    reviews=(_review(5, "CHANGES_REQUESTED"), _review(6, "COMMENTED")),
                ),
            ),
            False,
            id="review-followed-by-a-thread-reply-of-its-author",
        ),
        pytest.param(
            ["review:5"],
            replace(
                _snapshot(),
                activity=PullRequestActivity(
                    head_sha="abc123",
                    reviews=(
                        _review(5, "CHANGES_REQUESTED"),
                        _review(6, "CHANGES_REQUESTED"),
                    ),
                ),
            ),
            False,
            id="review-followed-by-another-change-request",
        ),
        pytest.param(
            ["review:5"],
            replace(
                _snapshot(),
                activity=PullRequestActivity(
                    head_sha="abc123", reviews=(_review(5, "CHANGES_REQUESTED"),)
                ),
            ),
            False,
            id="review-still-asks-for-changes",
        ),
        pytest.param(
            ["review_comment:5"],
            replace(_snapshot(), activity=None),
            None,
            id="activity-unread",
        ),
        pytest.param(
            ["unknown:5", "check_failed:old:lint"],
            _snapshot(),
            False,
            id="one-still-failing",
        ),
        pytest.param(
            ["unknown:5", "check_failed:old:lint"],
            replace(_snapshot(), state="closed"),
            True,
            id="closed",
        ),
        pytest.param(["unknown:5"], _snapshot(), None, id="unknown-kind"),
    ],
)
def test_wake_progress_reads_what_the_pull_request_solved(
    handled: list[str], snapshot: PullRequestSnapshot, expected: bool | None
) -> None:
    assert wake_progress(handled, snapshot) is expected
