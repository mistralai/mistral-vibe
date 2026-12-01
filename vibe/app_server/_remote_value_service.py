"""What the process services of the org config, the GrowthBook eval and the
model catalog share around their ``RemoteCache``: the service methods, the copy
on disk, and the check that a fetched value is still the signed-in account's.
Each service keeps its own refresh policy, file, parsing, first wait and answer
when there is no value.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Hashable
import time
from typing import Protocol

from vibe.core.utils.remote_cache import (
    Cached,
    CacheStore,
    Followed,
    RefreshPolicy,
    RemoteCache,
)


class AccountKey(Hashable, Protocol):
    """One account's value, on the endpoint it is fetched from."""

    @property
    def disk_key(self) -> str: ...

    def is_current(self) -> bool:
        """Whether a value fetched for this key is still the signed-in
        account's: a CLI OIDC sign-in during the fetch makes it another's.
        """
        ...


class SignedInToAnotherAccountError(Exception):
    """A fetch ended after a sign-in to another account: its answer is that
    account's, neither held for its key nor written to disk.
    """

    def __init__(self) -> None:
        super().__init__("Signed in to another account")


class DiskWrite[V](Protocol):
    def __call__(self, disk_key: str, value: V, /, *, stored_at: int) -> None: ...


class KeyedDiskStore[K: AccountKey, V]:
    """The copy on disk, shared with other Vibe processes."""

    def __init__(
        self, read: Callable[[str], tuple[V, int] | None], write: DiskWrite[V]
    ) -> None:
        self._read = read
        self._write = write

    def load(self, key: K) -> Cached[V] | None:
        record = self._read(key.disk_key)
        if record is None:
            return None
        value, stored_at = record
        return Cached(value, stored_at=stored_at)

    def save(self, key: K, entry: Cached[V]) -> None:
        if not key.is_current():
            return
        self._write(key.disk_key, entry.value, stored_at=int(entry.stored_at))


class RemoteValueService[K: AccountKey, R, V](ABC):
    """A value the process holds per account, fetched as ``R`` and held as
    ``V``. The account is checked before ``_parse``: an answer fetched for
    another account fails as such, not as a parse failure.
    """

    def __init__(
        self,
        name: str,
        policy: RefreshPolicy,
        *,
        store: CacheStore[K, V],
        first_wait_s: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._first_wait_s = first_wait_s
        self._cache: RemoteCache[K, V] = RemoteCache(
            name, policy, self._fetch, store=store, clock=clock
        )

    def on_changed(self, callback: Callable[[K], None]) -> Callable[[], None]:
        """Be told when the value held for a key changes, before any session
        loads it. Returns the function that stops the callback.
        """
        return self._cache.on_changed(callback)

    async def load(self, key: K | None) -> V | None:
        """The value held, reading the disk the first time; never fetched."""
        if key is None:
            return None
        entry = await self._cache.load(key)
        return entry.value if entry is not None else None

    def followed(self, key: K) -> Followed[K, V]:
        """The value a session follows, for a ``RemoteFollower``."""
        return self._cache.followed(key)

    async def close(self) -> None:
        await self._cache.close()

    async def _first(self, key: K) -> Cached[V] | None:
        """The value held for *key*, or the first one fetched for it within
        ``first_wait_s``. Raises ``RemoteFetchFailedError`` when the fetch
        failed, or failed recently.
        """
        return await self._cache.first(key, timeout_s=self._first_wait_s)

    async def _fetch(self, key: K) -> V:
        fetched = await self._request(key)
        if not key.is_current():
            raise SignedInToAnotherAccountError
        return self._parse(fetched)

    @abstractmethod
    async def _request(self, key: K) -> R: ...

    @abstractmethod
    def _parse(self, fetched: R) -> V: ...


__all__ = [
    "AccountKey",
    "DiskWrite",
    "KeyedDiskStore",
    "RemoteValueService",
    "SignedInToAnotherAccountError",
]
