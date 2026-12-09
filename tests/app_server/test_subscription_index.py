from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import stat

import pytest

from vibe.app_server import _subscription_index as index_module
from vibe.app_server._session_subscriptions import SessionSubscriptions
from vibe.app_server._subscription_index import (
    SubscriptionIndex,
    SubscriptionIndexError,
)
from vibe.core.subscriptions import ArchiveOnMerge, Subscription


def _subscription(number: int, **update: object) -> Subscription:
    return Subscription(
        id=f"sub-{number}",
        source="github_pull_request",
        routing_key=f"github:v1:repo:o/r:pull_request:{number}",
        external_key=f"github.com/o/r/pull/{number}",
    ).model_copy(update=update)


@pytest.fixture
def index(tmp_path: Path) -> SubscriptionIndex:
    return SubscriptionIndex(tmp_path / "subscriptions" / "index.json")


def _key(number: int) -> str:
    return f"github.com/o/r/pull/{number}"


@pytest.mark.asyncio
async def test_update_indexes_the_owned_subscriptions_that_can_wake(
    index: SubscriptionIndex,
) -> None:
    for number in (1, 2, 3, 4):
        await index.claim("s1", _key(number))

    await index.update(
        "s1",
        [
            _subscription(1),
            _subscription(2, state="paused"),
            _subscription(3, enabled=False),
            _subscription(4),
            _subscription(5),
        ],
    )

    assert await index.subscribed_external_keys() == {_key(1), _key(4)}


@pytest.mark.asyncio
async def test_claim_unowned_never_takes_a_pull_request_another_session_claimed(
    index: SubscriptionIndex,
) -> None:
    await index.claim("s2", _key(1))
    await index.claim("s1", _key(3))

    claimed = [await index.claim_unowned("s1", _key(number)) for number in (1, 2, 3)]

    assert claimed == [False, True, True]
    assert await index.owners() == {_key(1): "s2", _key(2): "s1", _key(3): "s1"}


@pytest.mark.asyncio
async def test_claim_unowned_can_leave_a_pull_request_to_its_archived_owner(
    index: SubscriptionIndex,
) -> None:
    await index.claim("s2", _key(1))
    await index.archive("s2")

    kept = await index.claim_unowned("s1", _key(1), archived_owner_counts=True)

    assert kept is False
    assert await index.owners() == {}
    assert await index.holder(_key(1)) == "s2"
    assert await index.claim_unowned("s1", _key(1)) is True
    assert await index.holder(_key(1)) == "s1"


@pytest.mark.asyncio
async def test_a_session_without_subscriptions_leaves_the_index(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    await index.claim("s1", _key(1))
    await index.update("s1", [_subscription(1)])

    await index.update("s1", [_subscription(1, state="ended")])
    await index.release("s1", _key(1))

    stored = json.loads((tmp_path / "subscriptions" / "index.json").read_text())
    assert stored == {
        "format": "vibe.subscription-index/v1",
        "sessions": {},
        "claims": {},
        "archived_claims": {},
    }
    assert await index.subscribed_external_keys() == frozenset()


@pytest.mark.asyncio
async def test_rebuild_reads_the_session_files_and_keeps_live_claims(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    sessions = tmp_path / "unified"
    for session_id, subscription in (
        ("s1", _subscription(1)),
        ("s2", _subscription(2, enabled=False)),
    ):
        await index.claim(session_id, subscription.external_key)
        store = SessionSubscriptions(
            sessions / session_id / "subscriptions.json", persistent=lambda: True
        )
        await store.upsert(subscription)
    await index.claim("gone", _key(9))
    (sessions / "gone").mkdir()
    (sessions / "s3").mkdir()
    (sessions / "s3" / "subscriptions.json").write_text("not-json")

    await index.rebuild(
        sorted(path for path in sessions.iterdir() if path.name != "gone"),
        scanned=list(sessions.iterdir()),
    )

    assert await index.owners() == {_key(1): "s1"}
    assert await index.subscribed_sessions() == {"s1": frozenset({_key(1)})}


@pytest.mark.asyncio
async def test_a_deleted_session_leaves_no_claim_or_entry(
    index: SubscriptionIndex,
) -> None:
    await index.claim("s1", _key(1))
    await index.update("s1", [_subscription(1)])
    await index.claim("s2", _key(2))
    await index.archive("s2")
    await index.claim("s3", _key(3))

    await index.forget(["s1", "s2"])

    assert await index.owners() == {_key(3): "s3"}
    assert await index.subscribed_sessions() == {}
    await index.unarchive("s2", [_subscription(2)])
    assert _key(2) not in await index.owners()


@pytest.mark.asyncio
async def test_rebuild_leaves_the_sessions_of_another_storage_root(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    sessions = tmp_path / "unified"
    store = SessionSubscriptions(
        sessions / "s1" / "subscriptions.json", persistent=lambda: True
    )
    await store.upsert(_subscription(1))
    await index.claim("s1", _key(1))
    await index.claim("elsewhere", _key(2))
    await index.update("elsewhere", [_subscription(2)])

    await index.rebuild([sessions / "s1"], scanned=[sessions / "s1"])

    assert await index.owners() == {_key(1): "s1", _key(2): "elsewhere"}
    assert await index.subscribed_sessions() == {
        "s1": frozenset({_key(1)}),
        "elsewhere": frozenset({_key(2)}),
    }


@pytest.mark.asyncio
async def test_a_corrupt_index_starts_over(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    path = tmp_path / "subscriptions" / "index.json"
    path.parent.mkdir()
    path.write_text("not-json")

    assert await index.subscribed_external_keys() == frozenset()
    await index.claim("s1", _key(1))
    await index.update("s1", [_subscription(1)])

    assert await index.subscribed_external_keys() == {_key(1)}


@pytest.mark.asyncio
async def test_an_index_of_a_newer_vibe_is_never_written_over(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    path = tmp_path / "subscriptions" / "index.json"
    path.parent.mkdir()
    newer = json.dumps({"format": "vibe.subscription-index/v2", "claims": {}})
    path.write_text(newer)

    with pytest.raises(SubscriptionIndexError):
        await index.claim("s1", _key(1))

    assert path.read_text() == newer


@pytest.mark.asyncio
async def test_a_field_a_newer_vibe_added_keeps_the_claims(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    path = tmp_path / "subscriptions" / "index.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps({
            "format": "vibe.subscription-index/v1",
            "claims": {_key(1): "s1"},
            "added_later": True,
        })
    )

    await index.claim("s2", _key(2))

    assert await index.owners() == {_key(1): "s1", _key(2): "s2"}


@pytest.mark.asyncio
async def test_an_index_that_cannot_be_read_keeps_its_claims(
    index: SubscriptionIndex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "subscriptions" / "index.json"
    await index.claim("s1", _key(1))
    stored = path.read_text()
    read_bytes = Path.read_bytes

    def failing_read(self: Path) -> bytes:
        if self == path:
            raise PermissionError("busy")
        return read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", failing_read)
    with pytest.raises(SubscriptionIndexError):
        await index.claim("s2", _key(2))
    monkeypatch.setattr(Path, "read_bytes", read_bytes)

    assert path.read_text() == stored


@pytest.mark.asyncio
async def test_a_lock_held_past_the_timeout_fails_as_an_index_error(
    index: SubscriptionIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def held(path: Path, *, timeout: float) -> AsyncIterator[None]:
        raise TimeoutError(f"Timed out waiting for {path}")
        yield

    monkeypatch.setattr(index_module, "async_file_lock", held)

    with pytest.raises(SubscriptionIndexError):
        await index.claim("s1", _key(1))


@pytest.mark.asyncio
async def test_a_failed_write_fails_as_an_index_error(
    index: SubscriptionIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_replace(path: Path, content: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(index_module, "atomic_replace", failing_replace)

    with pytest.raises(SubscriptionIndexError):
        await index.archive("s1")


@pytest.mark.asyncio
async def test_rebuild_keeps_a_claim_made_after_the_scan(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    sessions = tmp_path / "unified"
    (sessions / "s1").mkdir(parents=True)
    scanned_without_subscriptions = [sessions / "s1"]
    store = SessionSubscriptions(
        sessions / "s1" / "subscriptions.json", persistent=lambda: True
    )
    await store.upsert(_subscription(1))
    await index.claim("s1", _key(1))

    await index.rebuild([], scanned=scanned_without_subscriptions)

    assert await index.owners() == {_key(1): "s1"}


@pytest.mark.asyncio
async def test_rebuild_sets_aside_the_claims_of_an_archived_session(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    sessions = tmp_path / "unified"
    store = SessionSubscriptions(
        sessions / "s1" / "subscriptions.json", persistent=lambda: True
    )
    await store.upsert(_subscription(1))
    (sessions / "s1" / "meta.json").write_text(
        json.dumps({
            "session_id": "s1",
            "start_time": "2026-11-03T10:00:00+00:00",
            "end_time": None,
            "git_commit": None,
            "git_branch": None,
            "environment": {},
            "username": "dev",
            "archived_at": "2026-11-03T11:00:00+00:00",
        })
    )
    await index.claim("s1", _key(1))

    await index.rebuild([], scanned=[sessions / "s1"])
    owned_while_archived = await index.owners()
    await index.unarchive("s1", [_subscription(1)])

    assert owned_while_archived == {}
    assert await index.owners() == {_key(1): "s1"}


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
async def test_the_index_is_owner_only(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    await index.claim("s1", "github.com/o/r/pull/1")

    path = tmp_path / "subscriptions" / "index.json"
    assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
    assert stat.S_IMODE(path.parent.stat().st_mode) & 0o077 == 0


@pytest.mark.asyncio
async def test_a_claim_gives_the_pull_request_to_one_session(
    index: SubscriptionIndex,
) -> None:
    await index.claim("s1", _key(1))
    await index.claim("s1", _key(2))
    await index.update("s1", [_subscription(1), _subscription(2)])

    await index.claim("s2", _key(1))
    await index.update("s2", [_subscription(1)])
    # The superseded session's next write, from its older copy, keeps out.
    await index.update("s1", [_subscription(1), _subscription(2)])

    assert await index.owners() == {_key(1): "s2", _key(2): "s1"}
    assert await index.subscribed_sessions() == {
        "s1": frozenset({_key(2)}),
        "s2": frozenset({_key(1)}),
    }


@pytest.mark.asyncio
async def test_a_released_pull_request_belongs_to_nobody(
    index: SubscriptionIndex,
) -> None:
    await index.claim("s1", _key(1))
    await index.claim("s2", _key(1))

    await index.release("s2", _key(1))
    await index.update("s1", [_subscription(1)])
    assert await index.owner(_key(1)) is None
    assert await index.owners() == {}
    assert await index.subscribed_sessions() == {}


@pytest.mark.asyncio
async def test_transfer_gives_the_replacement_only_what_its_source_owns(
    index: SubscriptionIndex,
) -> None:
    await index.claim("source", _key(1))
    await index.update("source", [_subscription(1)])
    await index.claim("other", _key(2))

    moved = await index.transfer("source", "replacement")

    assert moved == {_key(1)}
    assert await index.owners() == {_key(1): "replacement", _key(2): "other"}
    assert "source" not in await index.subscribed_sessions()


@pytest.mark.asyncio
async def test_undoing_a_claim_gives_the_pull_request_back_as_it_was(
    index: SubscriptionIndex,
) -> None:
    await index.claim("s1", _key(1))
    await index.update("s1", [_subscription(1)])

    replaced = await index.claim("s2", _key(1))
    await index.undo_claim("s2", _key(1), replaced)

    assert await index.owners() == {_key(1): "s1"}
    assert await index.subscribed_sessions() == {"s1": frozenset({_key(1)})}


@pytest.mark.asyncio
async def test_undoing_a_claim_the_session_archived_meanwhile_gives_it_back(
    index: SubscriptionIndex,
) -> None:
    await index.claim("s1", _key(1))

    replaced = await index.claim("s2", _key(1))
    await index.archive("s2")
    await index.undo_claim("s2", _key(1), replaced)
    await index.unarchive("s2", [_subscription(1)])

    assert await index.owners() == {_key(1): "s1"}


@pytest.mark.asyncio
async def test_undoing_a_claim_the_session_already_had_keeps_one_entry(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    await index.claim("s1", _key(1))
    await index.update("s1", [_subscription(1)])

    replaced = await index.claim("s1", _key(1))
    await index.undo_claim("s1", _key(1), replaced)

    stored = json.loads((tmp_path / "subscriptions" / "index.json").read_text())
    assert len(stored["sessions"]["s1"]) == 1


@pytest.mark.asyncio
async def test_undoing_a_release_claims_the_pull_request_again(
    index: SubscriptionIndex,
) -> None:
    await index.claim("s1", _key(1))

    released = await index.release("s1", _key(1))
    await index.undo_release("s1", _key(1), released)

    assert await index.owners() == {_key(1): "s1"}


@pytest.mark.asyncio
async def test_undoing_a_claim_leaves_a_later_claim_alone(
    index: SubscriptionIndex,
) -> None:
    await index.claim("b", _key(1))

    replaced = await index.claim("a", _key(1))
    await index.claim("c", _key(1))
    await index.undo_claim("a", _key(1), replaced)

    assert await index.owners() == {_key(1): "c"}


@pytest.mark.asyncio
async def test_undoing_a_release_leaves_a_later_claim_alone(
    index: SubscriptionIndex,
) -> None:
    await index.claim("s1", _key(1))

    released = await index.release("s1", _key(1))
    await index.claim("s2", _key(1))
    await index.undo_release("s1", _key(1), released)

    assert await index.owners() == {_key(1): "s2"}


@pytest.mark.asyncio
async def test_transfer_moves_only_the_pull_requests_it_is_given(
    index: SubscriptionIndex,
) -> None:
    await index.claim("source", _key(1))
    await index.claim("source", _key(2))

    moved = await index.transfer("source", "replacement", only=frozenset({_key(1)}))

    assert moved == {_key(1)}
    assert await index.owners() == {_key(1): "replacement"}


@pytest.mark.asyncio
async def test_reading_the_owner_never_claims(index: SubscriptionIndex) -> None:
    unowned = await index.owner(_key(1))
    await index.claim("s1", _key(1))

    assert (unowned, await index.owner(_key(1))) == (None, "s1")


@pytest.mark.asyncio
async def test_unarchiving_gives_the_claim_back_unless_taken(
    index: SubscriptionIndex,
) -> None:
    await index.claim("s1", _key(1))
    await index.claim("s1", _key(2))
    await index.update("s1", [_subscription(1), _subscription(2)])

    await index.archive("s1")
    archived = await index.owners()
    await index.claim("s2", _key(2))
    await index.unarchive("s1", [_subscription(1), _subscription(2)])

    assert archived == {}
    assert await index.owners() == {_key(1): "s1", _key(2): "s2"}
    assert await index.subscribed_sessions() == {"s1": frozenset({_key(1)})}


def _waiting(number: int) -> Subscription:
    return _subscription(number, enabled=False, archive_on_merge=ArchiveOnMerge())


@pytest.mark.asyncio
async def test_sessions_waiting_for_a_merge_are_watched_until_archived(
    index: SubscriptionIndex,
) -> None:
    await index.update("s1", [_waiting(1)])
    await index.update("s2", [_waiting(1), _waiting(2)])

    assert await index.subscribed_sessions() == {
        "s1": {_key(1)},
        "s2": {_key(1), _key(2)},
    }
    assert await index.subscribed_external_keys() == frozenset()
    assert await index.owners() == {}

    await index.archive("s1")
    await index.forget(["s2"])

    assert await index.subscribed_sessions() == {}


@pytest.mark.asyncio
async def test_rebuild_finds_the_sessions_waiting_for_a_merge(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    session_dir = tmp_path / "unified" / "s1"
    store = SessionSubscriptions(
        session_dir / "subscriptions.json", persistent=lambda: True
    )
    unchecked = _waiting(2).model_copy(update={"archive_on_merge": None})
    await store.replace([_waiting(1), unchecked])

    await index.rebuild([session_dir], scanned=[session_dir])

    assert await index.subscribed_sessions() == {"s1": {_key(1)}}


@pytest.mark.asyncio
async def test_rebuild_keeps_a_session_that_started_waiting_after_the_scan(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    session_dir = tmp_path / "unified" / "s1"
    store = SessionSubscriptions(
        session_dir / "subscriptions.json", persistent=lambda: True
    )
    await store.replace([_waiting(1)])
    await index.update("s1", store.snapshot())

    await index.rebuild([], scanned=[session_dir])

    assert await index.subscribed_sessions() == {"s1": {_key(1)}}


@pytest.mark.asyncio
async def test_a_settled_default_outlives_its_session(index: SubscriptionIndex) -> None:
    await index.claim("s1", _key(1))
    await index.settle_default(_key(1))
    await index.settle_default(_key(1))
    await index.forget(["s1"])

    assert await index.default_settled(_key(1))
    assert not await index.default_settled(_key(2))


@pytest.mark.asyncio
async def test_only_the_latest_settled_defaults_are_kept(
    index: SubscriptionIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vibe.app_server._subscription_index._DEFAULTS_SETTLED_KEPT", 2)
    for number in (1, 2, 3):
        await index.settle_default(_key(number))

    assert not await index.default_settled(_key(1))
    assert await index.default_settled(_key(2))
    assert await index.default_settled(_key(3))
