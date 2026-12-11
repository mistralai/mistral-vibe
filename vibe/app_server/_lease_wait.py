"""Taking Vibe's session leases from async code: a lease taken in a thread is
let go when its caller is cancelled, and a closed change holds the store-wide
maintenance lease so an open elsewhere waits for it.

No target-runtime import: the local runtime's paths use it too.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from mistralai_vibe_local_harness.vibe import HarnessSessionBusyError
from mistralai_vibe_local_harness.vibe._storage import SessionLease

# The lease a maintenance pass holds while it holds Sessions' leases, as the
# local runtime and ``_unified_harness_backend_adapter`` name it.
_MAINTENANCE_LEASE = "process-output-cleanup"
_MAINTENANCE_LEASE_RETRY_SECONDS = 0.01


async def _acquire_lease(lease: SessionLease) -> None:
    """Take ``lease`` in a thread; a cancelled caller lets go of what the
    thread still takes. Raises ``HarnessSessionBusyError`` when it is held.
    """
    acquiring = asyncio.ensure_future(asyncio.to_thread(lease.acquire))
    try:
        await asyncio.shield(acquiring)
    except asyncio.CancelledError:
        await asyncio.gather(acquiring, return_exceptions=True)
        if lease.held:
            await asyncio.to_thread(lease.release)
        raise


@asynccontextmanager
async def _maintenance_pass(root: Path) -> AsyncIterator[None]:
    """Hold the maintenance lease of the store at ``root``, as a maintenance
    pass does: an open that finds a Session's lease held waits for it
    (``TargetSessionStore._take_lease``). Waits out another holder as the local
    runtime's open does: the caller holds nothing yet, so it cannot deadlock.
    """
    maintenance = SessionLease(root, _MAINTENANCE_LEASE)
    while True:
        try:
            await _acquire_lease(maintenance)
            break
        except HarnessSessionBusyError:
            await asyncio.sleep(_MAINTENANCE_LEASE_RETRY_SECONDS)
    try:
        yield
    finally:
        await asyncio.to_thread(maintenance.release)
