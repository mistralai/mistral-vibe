from __future__ import annotations

import threading
import time
from typing import Self

import pytest

import vibe.utils.keyring as keyring_utils


class SlowKeyring:
    """A keyring that holds ``value`` for ``env_key`` and takes ``delay_s`` to
    answer any read, as a locked Keychain does.

    Patched below the cache, where a read would run ``/usr/bin/security``, so
    the real keyring is never reached. Records the thread each read ran on.
    """

    def __init__(self, env_key: str, value: str, *, delay_s: float = 0.5) -> None:
        self._env_key = env_key
        self._value = value
        self._delay_s = delay_s
        self.read_threads: list[threading.Thread] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Self:
        monkeypatch.setattr(keyring_utils, "_is_keyring_disabled", lambda: False)
        monkeypatch.setattr(keyring_utils, "_get_uncached_password", self._read)
        return self

    def _read(
        self,
        username: str,
        *,
        search_legacy_services: bool,
        migrate_legacy: bool = True,
    ) -> str | None:
        del search_legacy_services, migrate_legacy
        self.read_threads.append(threading.current_thread())
        time.sleep(self._delay_s)
        return self._value if username == self._env_key else None
