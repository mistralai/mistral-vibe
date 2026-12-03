from __future__ import annotations

from pathlib import Path

from vibe.app_server._background_worker import BackgroundWorker
from vibe.app_server._subscription_index import subscription_index
from vibe.app_server._subscription_jobs import subscription_jobs
from vibe.app_server._unified_subscriptions import publish_subscribed_keys

# Imported, not only named, so a frozen build bundles the module the worker loads.
_JOBS = f"{subscription_jobs.__module__}:{subscription_jobs.__name__}"


class SubscriptionIndexRebuild:
    """Rebuilds the subscription index from the session files once per storage
    root and process: an index another build, or a crash, left behind may miss
    a session.
    """

    def __init__(self, worker: BackgroundWorker) -> None:
        self._worker = worker
        self._rebuilt: set[str] = set()
        worker.add_jobs(_JOBS)

    async def rebuild_once(self, storage_root: str) -> None:
        if storage_root in self._rebuilt:
            return
        found = await self._worker.run(
            "subscriptions.scan", {"storage_root": storage_root}
        )
        index = subscription_index()
        await index.rebuild(
            [Path(folder) for folder in found["subscribed"]],
            scanned=[Path(folder) for folder in found["scanned"]],
        )
        await publish_subscribed_keys(index)
        self._rebuilt.add(storage_root)


__all__ = ["SubscriptionIndexRebuild"]
