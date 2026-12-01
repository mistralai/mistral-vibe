from __future__ import annotations

import json
import os
from pathlib import Path
import stat

import pytest

from vibe.app_server._session_subscriptions import SessionSubscriptions
from vibe.app_server._subscription_index import SubscriptionIndex
from vibe.core.subscriptions import Subscription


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


@pytest.mark.asyncio
async def test_update_indexes_the_subscriptions_that_can_wake(
    index: SubscriptionIndex,
) -> None:
    await index.update(
        "s1",
        [
            _subscription(1),
            _subscription(2, state="paused"),
            _subscription(3, enabled=False),
        ],
    )
    await index.update("s2", [_subscription(1), _subscription(4)])

    assert await index.subscribed_external_keys() == {
        "github.com/o/r/pull/1",
        "github.com/o/r/pull/4",
    }


@pytest.mark.asyncio
async def test_a_session_without_subscriptions_leaves_the_index(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    await index.update("s1", [_subscription(1)])
    await index.update("s2", [_subscription(2)])

    await index.update("s1", [_subscription(1, state="ended")])
    await index.remove("s2")

    stored = json.loads((tmp_path / "subscriptions" / "index.json").read_text())
    assert stored == {"format": "vibe.subscription-index/v1", "sessions": {}}
    assert await index.subscribed_external_keys() == frozenset()


@pytest.mark.asyncio
async def test_rebuild_reads_the_session_files(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    await index.update("gone", [_subscription(9)])
    sessions = tmp_path / "unified"
    store = SessionSubscriptions(
        sessions / "s1" / "subscriptions.json", persistent=lambda: True
    )
    await store.upsert(_subscription(1))
    (sessions / "s2").mkdir()
    (sessions / "s3").mkdir()
    (sessions / "s3" / "subscriptions.json").write_text("not-json")

    await index.rebuild(sorted(sessions.iterdir()))

    assert await index.subscribed_external_keys() == {"github.com/o/r/pull/1"}


@pytest.mark.asyncio
async def test_a_corrupt_index_starts_over(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    path = tmp_path / "subscriptions" / "index.json"
    path.parent.mkdir()
    path.write_text("not-json")

    assert await index.subscribed_external_keys() == frozenset()
    await index.update("s1", [_subscription(1)])

    assert await index.subscribed_external_keys() == {"github.com/o/r/pull/1"}


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
async def test_the_index_is_owner_only(
    index: SubscriptionIndex, tmp_path: Path
) -> None:
    await index.update("s1", [_subscription(1)])

    path = tmp_path / "subscriptions" / "index.json"
    assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
    assert stat.S_IMODE(path.parent.stat().st_mode) & 0o077 == 0
