"""What the process services of the org config, the GrowthBook eval and the
model catalog share around their ``RemoteCache``: the service methods, the copy
on disk, and the check that a fetched value is still the signed-in account's.
Each service keeps its own refresh policy, file, parsing, first wait and answer
when there is no value.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass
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
    def principal(self) -> str: ...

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


@dataclass(frozen=True, slots=True)
class PrincipalVersionSnapshot:
    global_version: int
    principal_versions: Mapping[str, int]

    def version_for(self, principal: str | None) -> int:
        if principal is None:
            return self.global_version
        return max(self.global_version, self.principal_versions.get(principal, 0))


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
        notify_on_cold_load: bool = False,
        accept_stored: Callable[[K, Cached[V]], bool] | None = None,
    ) -> None:
        self._first_wait_s = first_wait_s
        self._version_seq = 0
        self._global_version = 0
        self._principal_versions: dict[str, int] = {}
        self._cache: RemoteCache[K, V] = RemoteCache(
            name,
            policy,
            self._fetch,
            store=store,
            clock=clock,
            notify_on_cold_load=notify_on_cold_load,
            accept_stored=accept_stored,
        )
        self._cache.on_adopted(lambda key: self._bump_principal_version(key.principal))

    def version_snapshot(self) -> PrincipalVersionSnapshot:
        return PrincipalVersionSnapshot(
            global_version=self._global_version,
            principal_versions=dict(self._principal_versions),
        )

    def version_for(self, principal: str | None) -> int:
        if principal is None:
            return self._global_version
        return max(self._global_version, self._principal_versions.get(principal, 0))

    def _bump_principal_version(self, principal: str | None) -> None:
        self._version_seq += 1
        if principal is None:
            self._global_version = self._version_seq
            self._principal_versions.clear()
            return
        self._principal_versions[principal] = self._version_seq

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

    def invalidate_principal(self, principal: str | None) -> None:
        self._bump_principal_version(principal)
        if principal is None:
            self._cache.invalidate(lambda _key: True)
            return
        self._cache.invalidate(lambda key: key.principal == principal)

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
    "PrincipalVersionSnapshot",
    "RemoteValueService",
    "SignedInToAnotherAccountError",
]
