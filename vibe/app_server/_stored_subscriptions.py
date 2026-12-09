"""Auto-fix for a session no process holds: listed, turned on or off, and
archived from its files (the caller holds its lease).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from vibe.app_server._pull_request_cache import PullRequestDetails
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_data_store import read_session_metadata
from vibe.app_server._session_projection import metadata_archived_at_ms
from vibe.app_server._session_subscriptions import (
    SUBSCRIPTIONS_FILE,
    SessionSubscriptions,
    SubscriptionStoreError,
    read_stored_subscriptions,
)
from vibe.app_server._subscription_index import (
    SubscriptionIndexError,
    subscription_index,
)
from vibe.app_server._unified_subscriptions import (
    apply_set,
    archived_session_error,
    clear_archive_on_merge_at,
    project_subscription,
    publish_subscribed_keys,
    pull_request_routing_keys,
)
from vibe.app_server.protocol import (
    ProtocolErrorCode,
    SubscriptionsListResponse,
    SubscriptionsSetParams,
    SubscriptionsSetResponse,
)
from vibe.observability.logging import logger


async def clear_stored_archive_on_merge(session_dir: Path) -> None:
    try:
        await clear_archive_on_merge_at(session_dir / SUBSCRIPTIONS_FILE)
    except SubscriptionStoreError:
        logger.warning("Could not clear archive-on-merge", exc_info=True)


async def set_stored_session_archived(session_dir: Path, *, archived: bool) -> None:
    index = subscription_index()
    try:
        if archived:
            await index.archive(session_dir.name)
        else:
            await index.unarchive(
                session_dir.name,
                await asyncio.to_thread(
                    read_stored_subscriptions, session_dir / SUBSCRIPTIONS_FILE
                ),
            )
        await publish_subscribed_keys(index)
    except SubscriptionIndexError:
        # The archive itself is saved; only who owns the PRs is stale.
        logger.warning(
            "Could not update PR auto-fix ownership on archive, session_id=%s",
            session_dir.name,
            exc_info=True,
        )


async def list_stored_subscriptions(
    session_dir: Path, *, available: bool, auto_fixable: list[str]
) -> SubscriptionsListResponse:
    subscriptions = await asyncio.to_thread(
        read_stored_subscriptions, session_dir / SUBSCRIPTIONS_FILE
    )
    owners = (
        await subscription_index().owners()
        if any(item.enabled for item in subscriptions)
        and not await asyncio.to_thread(_archived, session_dir)
        else None
    )
    return SubscriptionsListResponse(
        available=available,
        subscriptions=[
            project_subscription(
                item,
                owned=owners is None
                or owners.get(item.external_key) == session_dir.name,
            )
            for item in subscriptions
        ],
        auto_fixable=auto_fixable,
    )


def _archived(session_dir: Path) -> bool:
    return metadata_archived_at_ms(read_session_metadata(session_dir)) is not None


async def set_stored_subscription(
    session_dir: Path,
    params: SubscriptionsSetParams,
    *,
    watched: list[tuple[str, PullRequestDetails]],
    auto_fixable: list[str],
    archived: bool,
) -> SubscriptionsSetResponse:
    """Set auto-fix or archive-on-merge for a session no process holds (the
    caller holds its lease): it acts once it is loaded.
    """
    if (params.enabled or params.archive_on_merge) and archived:
        raise archived_session_error()
    routing_key = pull_request_routing_keys(watched).get(params.external_key)
    if routing_key is None or (
        params.enabled and params.external_key not in auto_fixable
    ):
        raise SessionBackendError(
            ProtocolErrorCode.INVALID_PARAMS,
            f"Auto-fix is not available for {params.external_key} in this session.",
        )
    store = SessionSubscriptions(
        session_dir / SUBSCRIPTIONS_FILE, persistent=lambda: True
    )
    try:
        await store.restore()
        subscription = await apply_set(
            store,
            params,
            session_id=session_dir.name,
            routing_key=routing_key,
            indexed=not archived,
            by="user",
        )
    except (SubscriptionStoreError, SubscriptionIndexError) as exc:
        raise SessionBackendError(ProtocolErrorCode.INTERNAL_ERROR, str(exc)) from exc
    return SubscriptionsSetResponse(subscription=project_subscription(subscription))


__all__ = [
    "clear_stored_archive_on_merge",
    "list_stored_subscriptions",
    "set_stored_session_archived",
    "set_stored_subscription",
]
